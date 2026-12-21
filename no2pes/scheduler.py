from __future__ import annotations

import atexit
import csv
import fcntl
import math
import os
import shutil
import signal
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

from . import config, grid, lsf, normalize, task, workqueue
from .config import relative_path
from .coordinates import Coord, coord_to_dict, fmt_R, fmt_r, fmt_theta


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _run_id() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")


class Logger:
    def __init__(self, path):
        self.path = Path(path)
        self.ok = True
        self._warned = False
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.touch(exist_ok=True)
        except OSError as exc:
            self.ok = False
            self._warn(exc)

    def _warn(self, exc):
        if self._warned:
            return
        self._warned = True
        try:
            print(
                f"warning: cannot write scheduler log {self.path}: {exc}",
                file=sys.stderr,
                flush=True,
            )
        except OSError:
            pass

    def log(self, message):
        line = f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {message}"
        try:
            print(line, flush=True)
        except OSError as exc:
            self._warn(exc)
        if not self.ok:
            return
        try:
            with self.path.open("a", encoding="utf-8") as handle:
                handle.write(line + "\n")
        except OSError as exc:
            self.ok = False
            self._warn(exc)


def _ensure_runtime_dirs(project):
    for key in ("runs_dir", "data_dir", "state_dir", "logs_dir"):
        Path(project[key]).mkdir(parents=True, exist_ok=True)
    (Path(project["state_dir"]) / "pools").mkdir(parents=True, exist_ok=True)
    workqueue.ensure_queue(Path(project["state_dir"]))


def _stage_key(stage):
    return {"stage1": "stage1", "stage2": "stage2"}.get(stage, str(stage))


def _state_path(project, stage=None):
    state_dir = Path(project["state_dir"])
    if stage:
        return state_dir / f"scheduler_{_stage_key(stage)}.json"
    return state_dir / "scheduler.json"


def read_state(project, stage=None):
    path = _state_path(project, stage)
    if not path.is_file():
        return {}
    try:
        return task.read_json(path)
    except (OSError, ValueError):
        return {}


def read_all_states(project):
    state_dir = Path(project["state_dir"])
    if not state_dir.exists():
        return []
    found = []
    for path in sorted(state_dir.glob("scheduler*.json")):
        try:
            data = task.read_json(path)
        except (OSError, ValueError):
            continue
        if isinstance(data, dict):
            found.append((path, data))
    return found


def _write_state(project, data, stage=None):
    task.write_json_atomic(
        _state_path(project, stage or data.get("stage")), data
    )


def _lock_path(project, stage):
    return Path(project["state_dir"]) / f"lock_{_stage_key(stage)}"


def _pid_alive(pid):
    if not pid:
        return False
    try:
        os.kill(int(pid), 0)
        return True
    except (ProcessLookupError, ValueError, OSError):
        return False


def _check_any_scheduler(project):
    state_dir = Path(project["state_dir"])
    if not state_dir.exists():
        return
    for path in sorted(state_dir.glob("lock*")):
        try:
            old_pid = int(path.read_text(encoding="utf-8").strip())
        except (ValueError, OSError):
            continue
        if _pid_alive(old_pid):
            raise SystemExit(
                f"scheduler is running (PID {old_pid}); stop it first"
            )


def _acquire_locks(project, stages):
    paths = []
    for stage in sorted(set(stages)):
        path = _lock_path(project, stage)
        while True:
            try:
                fd = os.open(
                    path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644
                )
            except FileExistsError:
                try:
                    old_pid = int(path.read_text(encoding="utf-8").strip())
                except (ValueError, OSError):
                    old_pid = 0
                if _pid_alive(old_pid):
                    _release_locks(paths)
                    raise SystemExit(
                        f"scheduler for {stage} is running (PID {old_pid}); "
                        f"remove {path} if it is stale"
                    )
                try:
                    path.unlink()
                except FileNotFoundError:
                    pass
                continue
            try:
                os.write(fd, str(os.getpid()).encode("utf-8"))
            finally:
                os.close(fd)
            paths.append(path)
            atexit.register(lambda path=path: path.unlink(missing_ok=True))
            break
    return paths


def _release_locks(paths):
    for path in paths:
        try:
            Path(path).unlink()
        except FileNotFoundError:
            pass


def _stop_path(project, stage):
    return Path(project["state_dir"]) / f"stop_{_stage_key(stage)}.flag"


def _stop_requested(project, stage):
    return _stop_path(project, stage).exists()


def _request_stop(project, stage):
    path = _stop_path(project, stage)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(_utc_now() + "\n", encoding="utf-8")


def _clear_stop(project, stage):
    try:
        _stop_path(project, stage).unlink()
    except FileNotFoundError:
        pass


def _task_stages_for_scope(stage):
    if stage is None or stage == "all":
        return ["eq", "stage2"]
    return {
        "stage1": ["eq"],
        "stage2": ["stage2"],
    }.get(stage, [stage])


def _managed_stages(stage):
    return {
        "stage1": {"eq"},
        "stage2": {"stage2"},
    }[stage]


def sync_tasks(root, project, specs, stage, logger=None):
    root = Path(root)
    desired = {spec.pid: spec for spec in specs}
    managed = _managed_stages(stage)
    created = activated = deactivated = 0
    template_path = Path(project["template"])
    job_queue = str(project.get("job_queue", "serial"))
    job_cores = int(project.get("job_cores", 8))

    for spec in specs:
        existing = task.load_task(spec.point_dir)
        if existing is None:
            task.create_task(
                point_dir=spec.point_dir,
                template_path=template_path,
                pid=spec.pid,
                stage=spec.stage,
                coords=spec.coords,
                project_root=root,
                job_queue=job_queue,
                job_cores=job_cores,
            )
            created += 1
        else:
            if not existing.get("active", True):
                task.set_active(spec.point_dir, True)
                activated += 1
            if not (spec.point_dir / "point.inp").is_file():
                task.create_task(
                    point_dir=spec.point_dir,
                    template_path=template_path,
                    pid=spec.pid,
                    stage=spec.stage,
                    coords=spec.coords,
                    project_root=root,
                    job_queue=job_queue,
                    job_cores=job_cores,
                )
            else:
                task.write_job_script(
                    spec.point_dir,
                    spec.pid,
                    root,
                    job_queue=job_queue,
                    job_cores=job_cores,
                )

    for point_dir in task.iter_task_dirs(Path(project["runs_dir"])):
        data = task.load_task(point_dir)
        if not data:
            continue
        if data.get("stage") not in managed:
            continue
        if data.get("pid") in desired:
            continue
        if data.get("active", True):
            task.set_active(point_dir, False)
            deactivated += 1

    if logger is not None:
        logger.log(
            f"sync: created={created} reactivated={activated} "
            f"deactivated={deactivated} total={len(specs)}"
        )
    return {"created": created, "activated": activated, "deactivated": deactivated}


def _task_state(point_dir):
    if task.is_done(point_dir):
        return "done"
    if (Path(point_dir) / "FAILED").exists():
        return "failed"
    data = task.load_task(point_dir) or {}
    if str(data.get("status", "pending")) == "blocked":
        return "blocked"
    return "pending"


def scan_states(specs):
    return {spec.pid: _task_state(spec.point_dir) for spec in specs}


def _queue_counts(state_dir):
    queue = Path(state_dir) / "queue"
    ready = queue / "ready"
    running = queue / "running"
    ready_count = (
        sum(1 for _ in ready.glob("*/*.task.json")) if ready.exists() else 0
    )
    running_count = (
        sum(1 for _ in running.glob("*/*/*.task.json"))
        if running.exists()
        else 0
    )
    return ready_count, running_count


def _queue_pids(state_dir):
    queue = Path(state_dir) / "queue"
    pids = set()
    for base in (queue / "ready", queue / "running"):
        if not base.exists():
            continue
        for path in base.rglob("*.task.json"):
            try:
                data = task.read_json(path)
            except (OSError, ValueError):
                continue
            pid = data.get("pid")
            if pid:
                pids.add(pid)
    return pids


def _remove_queue_pid(state_dir, pid):
    queue = Path(state_dir) / "queue"
    for base in (queue / "ready", queue / "running"):
        if not base.exists():
            continue
        for path in base.rglob("*.task.json"):
            try:
                data = task.read_json(path)
            except (OSError, ValueError):
                continue
            if data.get("pid") == pid:
                try:
                    path.unlink()
                except FileNotFoundError:
                    pass


def _archive_queue_results(state_dir, run_id):
    queue = Path(state_dir) / "queue"
    archive = queue / "archive" / run_id
    for name in ("done", "failed"):
        source_dir = queue / name
        if not source_dir.exists():
            continue
        destination = archive / name
        destination.mkdir(parents=True, exist_ok=True)
        for path in sorted(source_dir.glob("*.task.json")):
            target = destination / path.name
            if target.exists():
                target = destination / f"{path.stem}.{time.time_ns()}.json"
            try:
                os.replace(str(path), str(target))
            except OSError:
                pass


def _reset_queue(state_dir, run_id):
    queue = Path(state_dir) / "queue"
    workqueue.recover_running(state_dir)
    for name in ("ready",):
        target = queue / name
        if target.exists():
            shutil.rmtree(target)
    workqueue.ensure_queue(state_dir)
    _archive_queue_results(state_dir, run_id)


def _previous_live_pools(project, stage=None):
    state = read_state(project, stage)
    live = []
    for pool in state.get("pools", []) + state.get("serial_jobs", []):
        jobid = pool.get("jobid")
        stat = lsf.job_stat(jobid)
        if jobid and stat not in lsf.ENDED_STATES and stat:
            live.append(pool)
    return live


def _write_pool_state(
    project,
    run_id,
    stage,
    plan,
    pools,
    counts,
    status="running",
    serial_jobs=None,
):
    data = {
        "run_id": run_id,
        "stage": stage,
        "scheduler_pid": os.getpid(),
        "status": status,
        "cores": plan.cores,
        "pool_cores": plan.pool_cores,
        "pools_requested": plan.pools,
        "workers_per_pool": plan.workers_per_pool,
        "task_cores": plan.task_cores,
        "pools": pools,
        "counts": counts,
        "updated_utc": _utc_now(),
    }
    if serial_jobs is not None:
        data["serial_jobs"] = serial_jobs
    _write_state(project, data, stage=stage)


def _pool_desired(plan, stage, ready_count, running_count):
    outstanding = ready_count + running_count
    if outstanding <= 0:
        return 0
    needed = math.ceil(outstanding / max(1, plan.workers_per_pool))
    return min(plan.pools, max(1, needed))


def _submit_pool(project, plan, stage, run_id, index, logger):
    pool_id = f"{stage}_{run_id}_{index:02d}"
    pool_dir = Path(project["state_dir"]) / "pools" / pool_id
    lsf.write_pool_files(project, plan, pool_id, pool_dir, project["_root"])
    jobid = lsf.submit_pool(pool_dir)
    logger.log(
        f"pool {pool_id}: submitted JOBID={jobid} "
        f"cores={plan.pool_cores} workers={plan.workers_per_pool}"
    )
    return {
        "id": pool_id,
        "jobid": jobid,
        "submitted_utc": _utc_now(),
    }


def _donor_entries(root, candidate_pids, specs_by_pid):
    entries = []
    for pid in candidate_pids:
        spec = specs_by_pid.get(pid)
        if spec is None:
            continue
        entries.append(
            {"pid": pid, "dir": relative_path(root, spec.point_dir)}
        )
    return entries


def _terminal_failure_reason(point_dir):
    try:
        failed = task.read_json(Path(point_dir) / "FAILED")
    except (OSError, ValueError):
        return ""
    if not isinstance(failed, dict):
        return ""
    return str(failed.get("reason") or "")


def _record_terminal_failure(project, spec, attempt, reason=""):
    data = task.load_task(spec.point_dir) or {}
    if data.get("failure_recorded"):
        return
    reason = reason or data.get("reason", "")
    if not (spec.point_dir / "FAILED").exists():
        task.write_failed(
            spec.point_dir,
            {
                "pid": spec.pid,
                "attempt": attempt,
                "finished_utc": _utc_now(),
                "reason": reason,
            },
        )
    task.record_failed_point(
        project,
        spec.point_dir,
        attempt=attempt,
        reason=reason,
        max_attempts=project.get("max_attempts", 2),
    )
    task.update_task(
        spec.point_dir,
        failure_recorded=True,
        failure_recorded_utc=_utc_now(),
    )


def _record_existing_terminal_failures(project, specs):
    max_attempts = int(project.get("max_attempts", 2))
    for spec in specs:
        if not (spec.point_dir / "FAILED").exists():
            continue
        data = task.load_task(spec.point_dir) or {}
        attempt = int(data.get("attempt", 0))
        if attempt < max_attempts:
            continue
        _record_terminal_failure(
            project,
            spec,
            attempt,
            _terminal_failure_reason(spec.point_dir) or data.get("reason", ""),
        )


def _requeue_transient_failures(project, specs, states, logger=None):
    max_attempts = int(project.get("max_attempts", 2))
    for spec in specs:
        if states.get(spec.pid) != "failed":
            continue
        data = task.load_task(spec.point_dir) or {}
        attempt = int(data.get("attempt", 0))
        if attempt >= max_attempts:
            continue
        task.clear_status(spec.point_dir)
        task.update_task(spec.point_dir, status="pending")
        states[spec.pid] = "pending"
        if logger is not None:
            logger.log(
                f"{spec.pid}: transient failure attempt {attempt}; requeued"
            )


def _process_notifications(
    project,
    state_dir,
    specs_by_pid,
    states,
    done,
    terminal_failed,
    queued_pids,
    tried_donors,
    logger,
):
    queue = Path(state_dir) / "queue"
    max_attempts = int(project.get("max_attempts", 2))
    for name in ("done", "failed"):
        source_dir = queue / name
        if not source_dir.exists():
            continue
        for path in sorted(source_dir.glob("*.task.json")):
            try:
                data = task.read_json(path)
            except (OSError, ValueError):
                data = {}
            pid = data.get("pid")
            if pid:
                queued_pids.discard(pid)
                if name == "done":
                    states[pid] = "done"
                    done.add(pid)
                    if logger is not None:
                        logger.log(f"{pid}: done")
                else:
                    states[pid] = "failed"
                    spec = specs_by_pid.get(pid)
                    if spec is None:
                        terminal_failed.add(pid)
                        continue
                    failed = {}
                    try:
                        failed = task.read_json(spec.point_dir / "FAILED")
                    except (OSError, ValueError):
                        pass
                    for entry in failed.get("donors_tried", []):
                        donor_pid = entry.get("pid")
                        if donor_pid:
                            tried_donors.setdefault(pid, set()).add(donor_pid)
                    current = task.load_task(spec.point_dir) or {}
                    attempt = int(current.get("attempt", 0))
                    if attempt >= max_attempts:
                        terminal_failed.add(pid)
                        _record_terminal_failure(
                            project,
                            spec,
                            attempt,
                            failed.get("reason", "") if isinstance(failed, dict) else "",
                        )
                        if logger is not None:
                            logger.log(
                                f"{pid}: failed terminally after {attempt} "
                                "attempts"
                            )
                    else:
                        task.clear_status(spec.point_dir)
                        task.update_task(spec.point_dir, status="pending")
                        states[pid] = "pending"
                        if logger is not None:
                            logger.log(
                                f"{pid}: failed attempt {attempt}; will retry"
                            )
            archive_dir = queue / "archive" / path.stem
            archive_dir.mkdir(parents=True, exist_ok=True)
            try:
                os.replace(str(path), str(archive_dir / path.name))
            except OSError:
                pass


def _recover_pool_running(state_dir, pool_id, specs_by_pid, logger=None):
    running = Path(state_dir) / "queue" / "running" / str(pool_id)
    if not running.exists():
        return 0
    count = 0
    for source in sorted(running.glob("*/*.task.json")):
        try:
            data = task.read_json(source)
        except (OSError, ValueError):
            data = {}
        pid = data.get("pid")
        spec = specs_by_pid.get(pid) if pid else None
        if spec is not None and task.is_done(spec.point_dir):
            destination = Path(state_dir) / "queue" / "done" / source.name
            destination.parent.mkdir(parents=True, exist_ok=True)
            os.replace(str(source), str(destination))
            count += 1
            continue
        if spec is not None and (spec.point_dir / "FAILED").exists():
            destination = Path(state_dir) / "queue" / "failed" / source.name
            destination.parent.mkdir(parents=True, exist_ok=True)
            os.replace(str(source), str(destination))
            count += 1
            continue
        if pid:
            workqueue.enqueue(state_dir, data)
            try:
                source.unlink()
            except FileNotFoundError:
                pass
            count += 1
    if count and logger is not None:
        logger.log(f"pool {pool_id}: recovered {count} running task(s)")
    return count


def _pool_health(project, pools, stopping, logger, state_dir=None, specs_by_pid=None):
    alive = []
    for pool in pools:
        jobid = pool.get("jobid")
        stat = lsf.job_stat(jobid)
        if jobid and lsf.job_alive(jobid):
            if stopping and stat in (
                "PEND",
                "PSUSP",
                "USUSP",
                "SSUSP",
                "WAIT",
            ):
                lsf.kill_job(jobid)
                logger.log(
                    f"pool {pool['id']}: bkill queued job {jobid}"
                )
                continue
            alive.append(pool)
            continue
        if stat == "UNKNOWN":
            alive.append(pool)
            continue
        if stat in lsf.ENDED_STATES or not stat:
            logger.log(f"pool {pool['id']}: ended (state {stat or 'not-found'})")
            if state_dir is not None and specs_by_pid is not None:
                _recover_pool_running(
                    state_dir, pool["id"], specs_by_pid, logger
                )
            continue
        alive.append(pool)
    return alive


def _counts(specs, states):
    counts = {
        "total": len(specs),
        "done": 0,
        "failed": 0,
        "blocked": 0,
        "pending": 0,
        "inactive": 0,
    }
    for spec in specs:
        state = states.get(spec.pid, "pending")
        if state == "done":
            counts["done"] += 1
        elif state == "failed":
            counts["failed"] += 1
        elif state == "blocked":
            counts["blocked"] += 1
        else:
            counts["pending"] += 1
    return counts


def _stage2_normalization(root, project, specs):
    lines = grid.load_lines(root)
    equilibrium = grid.validate_lines(lines, project)["equilibrium"]
    coords = [equilibrium] + [spec.coords for spec in specs]
    return normalize.Normalization.from_coords(coords), equilibrium


def _write_normalized_stage2(root, project, specs):
    normalization, equilibrium = _stage2_normalization(root, project, specs)
    items = [
        {
            "pid": "eq",
            "stage": "eq",
            "point_dir": relative_path(root, root / "runs" / "stage1" / "eq"),
            "coords": equilibrium,
        }
    ]
    items.extend(
        {
            "pid": spec.pid,
            "stage": spec.stage,
            "point_dir": relative_path(root, spec.point_dir),
            "coords": spec.coords,
        }
        for spec in specs
    )
    points = normalize.build_points(items, normalization)
    csv_path = Path(project["data_dir"]) / "normalized_stage2.csv"
    json_path = Path(project["data_dir"]) / "normalized_stage2.json"
    count = normalize.write_table(csv_path, json_path, points, normalization)
    return normalization, equilibrium, count


def _done_index(normalization, done_specs):
    points = [
        normalize.NormalizedPoint(
            pid=spec.pid,
            stage=spec.stage,
            point_dir=spec.point_dir,
            coords=spec.coords,
            nr=normalization.normalize(spec.coords)[0],
            nR=normalization.normalize(spec.coords)[1],
            ntheta=normalization.normalize(spec.coords)[2],
        )
        for spec in done_specs
    ]
    return normalize.NeighborIndex(points, normalization=normalization, cell_size=0.05)


def _enqueue_stage2_ready(
    root,
    project,
    state_dir,
    specs_by_pid,
    eq_spec,
    normalization,
    index,
    states,
    done,
    queued_pids,
    tried_donors,
    terminal_failed,
    only_pids,
    queue_limit,
    logger,
):
    eq_norm = normalization.normalize(eq_spec.coords)
    eq_dist = lambda coord: math.sqrt(
        (normalization.normalize(coord)[0] - eq_norm[0]) ** 2
        + (normalization.normalize(coord)[1] - eq_norm[1]) ** 2
        + (normalization.normalize(coord)[2] - eq_norm[2]) ** 2
    )
    ready = []
    for pid, spec in specs_by_pid.items():
        if spec.stage == "eq":
            continue
        if only_pids is not None and pid not in only_pids:
            continue
        if states.get(pid) != "pending" or pid in queued_pids:
            continue
        if pid in terminal_failed:
            continue
        target = normalization.normalize(spec.coords)
        nearest = index.nearest_normalized(
            target,
            k=max(1, int(project.get("donor_candidates", 3))),
            predicate=lambda point: point.pid in done,
            exclude_pid=pid,
        )
        nearest = [
            item for item in nearest
            if item[1].pid not in tried_donors.get(pid, set())
        ]
        if not nearest:
            if project.get("fresh_fallback", False):
                donor_pids = []
            else:
                current = task.load_task(spec.point_dir) or {}
                if int(current.get("attempt", 0)) > 0:
                    terminal_failed.add(pid)
                    task.update_task(spec.point_dir, status="failed")
                    _record_terminal_failure(
                        project,
                        spec,
                        current.get("attempt", 0),
                        "no alternative donor",
                    )
                    states[pid] = "failed"
                    if logger is not None:
                        logger.log(f"{pid}: no alternative donor; failed")
                continue
        else:
            donor_pids = [item[1].pid for item in nearest]
        donors = _donor_entries(root, donor_pids, specs_by_pid)
        ready.append(
            (
                eq_dist(spec.coords),
                nearest[0][0] if nearest else math.inf,
                pid,
                donors,
            )
        )
    ready.sort(key=lambda item: (item[0], item[1], item[2]))
    queued = []
    for _eq_dist, _nearest_dist, pid, donors in ready:
        if queue_limit is not None and len(queued) >= queue_limit:
            break
        spec = specs_by_pid[pid]
        data = task.load_task(spec.point_dir) or {}
        attempt = int(data.get("attempt", 0)) + 1
        queue_data = {
            "pid": pid,
            "task_dir": relative_path(root, spec.point_dir),
            "stage": spec.stage,
            "coords": coord_to_dict(spec.coords),
            "input_sha256": data.get("input_sha256"),
            "donors": donors,
            "attempt": attempt,
        }
        workqueue.enqueue(state_dir, queue_data)
        task.update_task(
            spec.point_dir,
            status="queued",
            parent=donors[0]["pid"] if donors else None,
            donors=donors,
            fresh=False,
            attempt=attempt,
            submitted_ns=time.time_ns(),
            submitted_utc=_utc_now(),
            enqueued_utc=_utc_now(),
        )
        states[pid] = "pending"
        queued_pids.add(pid)
        queued.append(pid)
        if logger is not None:
            donor_text = ",".join(entry["pid"] for entry in donors) or "fresh"
            logger.log(
                f"{pid}: queued attempt={attempt} "
                f"donors={donor_text}"
            )
    return queued


def _stage1_specs(root, project):
    lines = grid.load_lines(root)
    return grid.build_stage1_specs(root, project, lines), lines


def _stage2_specs(root, project, grid_path=None):
    return grid.build_stage2_specs(root, project, grid_path)


def generate_stage(root, stage, grid_path=None, rebuild_grid=False):
    root = Path(root)
    project = config.load_project(root)
    _ensure_runtime_dirs(project)
    logger = Logger(Path(project["logs_dir"]) / "scheduler.log")
    if stage == "stage1":
        specs, _lines = _stage1_specs(root, project)
        sync_tasks(root, project, specs, "stage1", logger=logger)
        print(f"generated stage1 inputs: {len(specs)} task")
        return 0
    if stage == "stage2":
        path, rebuilt, count = grid.ensure_stage2_file(
            root, project, path=grid_path, rebuild=rebuild_grid
        )
        specs = _stage2_specs(root, project, str(path))
        sync_tasks(root, project, specs, "stage2", logger=logger)
        _norm, _eq, ncount = _write_normalized_stage2(root, project, specs)
        print(
            f"generated stage2 inputs: {len(specs)} tasks; "
            f"stage2 points: {path} ({count if count is not None else len(specs)}); "
            f"normalized table: data/normalized_stage2.csv ({ncount} points)"
        )
        return 0
    raise SystemExit(f"unsupported generate stage: {stage}")


def verify_generated(root, stage, grid_path=None):
    root = Path(root)
    project = config.load_project(root)
    if stage == "stage1":
        specs, _lines = _stage1_specs(root, project)
    elif stage == "stage2":
        specs = _stage2_specs(root, project, grid_path)
    else:
        raise SystemExit(f"unsupported submit stage: {stage}")
    missing = []
    for spec in specs:
        for name in ("task.json", "point.inp", "job.sh"):
            if not (spec.point_dir / name).is_file():
                missing.append(f"{spec.pid}/{name}")
                break
    if missing:
        sample = ", ".join(missing[:10])
        raise SystemExit(
            f"{len(missing)} generated file(s) are missing (e.g. {sample}); "
            f"run `./pesctl generate {stage}` first"
        )
    return len(specs)


def plan_stage(root, stage, cores=None, grid_path=None, limit=20):
    root = Path(root)
    project = config.load_project(root)
    if stage == "stage1":
        specs, _lines = _stage1_specs(root, project)
        states = scan_states(specs)
        counts = _counts(specs, states)
        print("stage: stage1")
        print(f"tasks: total={counts['total']} done={counts['done']} "
              f"pending={counts['pending']} failed={counts['failed']}")
        print("ready preview:")
        for spec in specs[:limit]:
            print(f"  {spec.pid:45s} dir={relative_path(root, spec.point_dir)}")
        return 0
    if stage == "stage2":
        path, _rebuilt, _count = grid.ensure_stage2_file(root, project, path=grid_path)
        specs = _stage2_specs(root, project, str(path))
        plan = lsf.plan_resources(project, cores)
        states = scan_states(specs)
        counts = _counts(specs, states)
        print("stage: stage2")
        print(
            f"mode: pool cores={plan.cores} -> pools={plan.pools}, "
            f"workers_per_pool={plan.workers_per_pool}, "
            f"concurrent_tasks={plan.concurrent_tasks}"
        )
        print(
            f"tasks: total={counts['total']} done={counts['done']} "
            f"pending={counts['pending']} failed={counts['failed']}"
        )
        print(f"points file: {path}")
        print("preview:")
        for spec in specs[:limit]:
            print(f"  {spec.pid:55s} dir={relative_path(root, spec.point_dir)}")
        return 0
    raise SystemExit(f"unsupported plan stage: {stage}")


def run_stage1(root, poll=None, logger=None):
    root = Path(root)
    project = config.load_project(root)
    specs, _lines = _stage1_specs(root, project)
    spec = specs[0]
    _ensure_runtime_dirs(project)
    state_dir = Path(project["state_dir"])
    if logger is None:
        logger = Logger(Path(project["logs_dir"]) / "scheduler.log")
    lock_paths = _acquire_locks(project, ["stage1"])
    try:
        _clear_stop(project, "stage1")
        workqueue.clear_stop(state_dir)
        run_id = _run_id()
        sync_tasks(root, project, specs, "stage1", logger=logger)
        plan = lsf.plan_resources(project, project.get("cores"))
        max_attempts = int(project.get("max_attempts", 2))
        serial_jobs = []
        stopping = False
        poll_seconds = max(1, int(poll or project.get("poll", 15)))
        logger.log(f"start stage=stage1 queue={project.get('job_queue', 'serial')}")
        while True:
            if _stop_requested(project, "stage1"):
                if not stopping:
                    stopping = True
                    logger.log("stop requested: no new stage1 job will be submitted")
                for job in serial_jobs:
                    if lsf.job_stat(job.get("jobid")) in (
                        "PEND", "PSUSP", "USUSP", "SSUSP", "WAIT"
                    ):
                        lsf.kill_job(job.get("jobid"))
            for job in list(serial_jobs):
                if lsf.job_alive(job.get("jobid")) or lsf.job_stat(job.get("jobid")) == "UNKNOWN":
                    continue
                serial_jobs.remove(job)
                if task.is_done(spec.point_dir):
                    logger.log("eq: done")
                    continue
                data = task.load_task(spec.point_dir) or {}
                attempt = int(data.get("attempt", 0))
                if attempt >= max_attempts:
                    _record_terminal_failure(
                        project,
                        spec,
                        attempt,
                        _terminal_failure_reason(spec.point_dir),
                    )
                    logger.log(f"eq: failed terminally after {attempt} attempts")
                    continue
                task.clear_status(spec.point_dir)
                task.update_task(spec.point_dir, status="pending")
                logger.log(f"eq: attempt {attempt} failed; will retry")
            if not serial_jobs and not task.is_done(spec.point_dir) and not stopping:
                data = task.load_task(spec.point_dir) or {}
                previous_attempt = int(data.get("attempt", 0))
                if previous_attempt >= max_attempts:
                    break
                attempt = previous_attempt + 1
                task.update_task(
                    spec.point_dir,
                    status="queued",
                    attempt=attempt,
                    submitted_ns=time.time_ns(),
                    submitted_utc=_utc_now(),
                    enqueued_utc=_utc_now(),
                )
                try:
                    jobid = lsf.submit_task(spec.point_dir)
                except Exception as exc:
                    logger.log(f"eq: bsub failed: {exc}")
                    task.update_task(spec.point_dir, status="pending")
                    break
                serial_jobs.append({
                    "pid": "eq",
                    "jobid": jobid,
                    "task_dir": relative_path(root, spec.point_dir),
                    "submitted_utc": _utc_now(),
                })
                logger.log(f"eq: submitted JOBID={jobid} attempt={attempt}")
            counts = _counts(specs, scan_states(specs))
            _write_pool_state(
                project, run_id, "stage1", plan, [], counts,
                status="stopping" if stopping else "running",
                serial_jobs=serial_jobs,
            )
            if task.is_done(spec.point_dir):
                break
            if stopping and not serial_jobs:
                break
            time.sleep(poll_seconds)
        counts = _counts(specs, scan_states(specs))
        status = "stopped" if stopping else "finished"
        _write_pool_state(project, run_id, "stage1", plan, [], counts, status=status, serial_jobs=[])
        logger.log(
            f"finish: status={status} done={counts['done']}/{counts['total']}"
        )
        return 0 if counts["done"] == counts["total"] else 1
    finally:
        _release_locks(lock_paths)


def run_stage2(
    root,
    cores=None,
    poll=None,
    max_cycles=None,
    logger=None,
    grid_path=None,
    only_pids=None,
):
    root = Path(root)
    project = config.load_project(root)
    path, _rebuilt, _count = grid.ensure_stage2_file(root, project, path=grid_path)
    specs = _stage2_specs(root, project, str(path))
    specs_by_pid = {spec.pid: spec for spec in specs}
    stage1_specs, lines = _stage1_specs(root, project)
    eq_spec = stage1_specs[0]
    all_specs_by_pid = {"eq": eq_spec, **specs_by_pid}
    if not task.is_done(eq_spec.point_dir) or not (eq_spec.point_dir / "no2.wfu").is_file():
        raise SystemExit("stage1 equilibrium is not done; run ./pesctl run stage1 first")
    plan = lsf.plan_resources(project, cores)
    _ensure_runtime_dirs(project)
    state_dir = Path(project["state_dir"])
    if logger is None:
        logger = Logger(Path(project["logs_dir"]) / "scheduler.log")
    normalization, equilibrium, _ncount = _write_normalized_stage2(root, project, specs)
    logger.log(
        f"start stage=stage2 cores={plan.cores} pools={plan.pools} "
        f"workers_per_pool={plan.workers_per_pool} task_cores={plan.task_cores}"
    )
    lock_paths = _acquire_locks(project, ["stage2"])
    live = _previous_live_pools(project, "stage2")
    if live:
        sample = ", ".join(f"{p.get('id')}:{p.get('jobid')}" for p in live)
        _release_locks(lock_paths)
        raise SystemExit(
            f"previous pool jobs are still running ({sample}); "
            "run `./pesctl stop --now` first"
        )
    workqueue.clear_stop(state_dir)
    run_id = _run_id()
    _reset_queue(state_dir, run_id)
    sync_tasks(root, project, specs, "stage2", logger=logger)
    states = scan_states(specs)
    _record_existing_terminal_failures(project, specs)
    _requeue_transient_failures(project, specs, states, logger)
    done = {"eq"} if task.is_done(eq_spec.point_dir) else set()
    done |= {spec.pid for spec in specs if task.is_done(spec.point_dir)}
    target_pids = set(only_pids) if only_pids is not None else {s.pid for s in specs}
    queued_pids = set()
    terminal_failed = set()
    tried_donors = {}
    pools = []
    stopping = False
    stop_signal = {"value": False}
    pool_index = 0
    cycles = 0
    poll_seconds = max(1, int(poll or project.get("poll", 15)))

    def _handle_signal(signum, frame):
        stop_signal["value"] = True
        logger.log(f"received signal {signum}; requesting stop")
        workqueue.request_stop(state_dir)

    old_handlers = {}
    if threading.current_thread() is threading.main_thread():
        for sig in (signal.SIGINT, signal.SIGTERM):
            old_handlers[sig] = signal.getsignal(sig)
            signal.signal(sig, _handle_signal)

    try:
        while True:
            cycles += 1
            if max_cycles is not None and cycles > max_cycles:
                logger.log(f"max_cycles={max_cycles} reached; stopping loop")
                break
            if stop_signal["value"] or workqueue.stop_requested(state_dir):
                if not stopping:
                    stopping = True
                    logger.log("stop requested: no new tasks will be queued")
            if stopping:
                for pool in pools:
                    if lsf.job_stat(pool.get("jobid")) in (
                        "PEND", "PSUSP", "USUSP", "SSUSP", "WAIT"
                    ):
                        lsf.kill_job(pool.get("jobid"))
                pools = _pool_health(
                    project, pools, True, logger, state_dir, specs_by_pid
                )
                if not pools:
                    break
                _write_pool_state(
                    project, run_id, "stage2", plan, pools,
                    _counts(specs, states), status="stopping",
                )
                time.sleep(poll_seconds)
                continue

            stale_seconds = float(project.get("stale_running_hours", 2)) * 3600
            recovered = workqueue.recover_stale_running(state_dir, stale_seconds)
            if recovered:
                logger.log(f"recovered {recovered} stale running task(s)")
            _process_notifications(
                project, state_dir, specs_by_pid, states, done,
                terminal_failed, queued_pids, tried_donors, logger,
            )
            done_specs = [eq_spec] + [
                spec for spec in specs if spec.pid in done
            ]
            index = _done_index(normalization, done_specs)
            ready_count, running_count = _queue_counts(state_dir)
            queue_limit = max(
                0,
                plan.concurrent_tasks * 2 - ready_count - running_count,
            )
            _enqueue_stage2_ready(
                root, project, state_dir, all_specs_by_pid, eq_spec,
                normalization, index, states, done, queued_pids,
                tried_donors, terminal_failed, target_pids, queue_limit, logger,
            )
            ready_count, running_count = _queue_counts(state_dir)
            desired = min(
                plan.pools,
                _pool_desired(plan, "stage2", ready_count, running_count),
            )
            pools = _pool_health(
                project, pools, False, logger, state_dir, specs_by_pid
            )
            while len(pools) < desired:
                pool_index += 1
                try:
                    pools.append(
                        _submit_pool(
                            project, plan, "stage2", run_id, pool_index, logger
                        )
                    )
                except Exception as exc:
                    logger.log(f"pool submission failed: {exc}")
                    break
            counts = _counts(specs, states)
            _write_pool_state(project, run_id, "stage2", plan, pools, counts)
            unfinished = [
                spec for spec in specs
                if spec.pid in target_pids
                and states.get(spec.pid) not in ("done", "failed")
            ]
            if not unfinished and ready_count == 0 and running_count == 0:
                pools = _pool_health(
                    project, pools, True, logger, state_dir, specs_by_pid
                )
                if not pools:
                    break
                for pool in pools:
                    lsf.kill_job(pool.get("jobid"))
                pools = []
                break
            time.sleep(poll_seconds)
        final_states = scan_states(specs)
        counts = _counts(specs, final_states)
        status = "stopped" if stopping else "finished"
        _write_pool_state(
            project, run_id, "stage2", plan, pools, counts, status=status
        )
        logger.log(
            f"finish: status={status} done={counts['done']}/{counts['total']} "
            f"failed={counts['failed']} pending={counts['pending']}"
        )
        if only_pids is not None:
            target_specs = [spec for spec in specs if spec.pid in target_pids]
            target_counts = _counts(target_specs, final_states)
        else:
            target_counts = counts
        return (
            0
            if target_counts["failed"] == 0 and target_counts["pending"] == 0
            else 1
        )
    except Exception as exc:
        logger.log(f"fatal scheduler error: {type(exc).__name__}: {exc}")
        try:
            _write_pool_state(
                project, run_id, "stage2", plan, pools,
                _counts(specs, states), status="failed",
            )
        except Exception:
            pass
        raise
    finally:
        for sig, handler in old_handlers.items():
            signal.signal(sig, handler)
        _release_locks(lock_paths)


def preflight_stage2(root):
    """Compatibility check for older CLIs and a friendlier error message."""
    root = Path(root)
    project = config.load_project(root)
    specs, _lines = _stage1_specs(root, project)
    eq_spec = specs[0]
    if not task.is_done(eq_spec.point_dir) or not (
        eq_spec.point_dir / "no2.wfu"
    ).is_file():
        raise SystemExit(
            "stage1 equilibrium is not done or has no no2.wfu: "
            f"{eq_spec.point_dir}; run ./pesctl submit stage1 first"
        )
    return 0


def run_stage(
    root,
    stage,
    cores=None,
    poll=None,
    grid_path=None,
    max_cycles=None,
    logger=None,
):
    if stage == "stage1":
        return run_stage1(root, poll=poll, logger=logger)
    if stage == "stage2":
        return run_stage2(
            root,
            cores=cores,
            poll=poll,
            grid_path=grid_path,
            max_cycles=max_cycles,
            logger=logger,
        )
    raise SystemExit(f"unsupported stage: {stage}")


def _load_bad_points(path):
    path = Path(path)
    if not path.is_file():
        raise SystemExit(f"bad point CSV not found: {path}")
    rows = []
    with path.open("r", encoding="utf-8", newline="") as handle:
        reader = csv.DictReader(handle)
        for item in reader:
            try:
                rows.append(
                    Coord(
                        r=float(item["r"]),
                        R=float(item["R"]),
                        theta=float(item["theta"]),
                    )
                )
            except (KeyError, TypeError, ValueError):
                continue
    return rows


def _coord_folder_tag(coord: Coord) -> str:
    return (
        f"r_{fmt_r(coord.r)}_R_{fmt_R(coord.R)}"
        f"_th_{fmt_theta(coord.theta)}"
    )


def retry_stage2(
    root,
    points_path=None,
    max_jobs=None,
    submit=True,
    dry_run=False,
):
    root = Path(root)
    project = config.load_project(root)
    path = Path(points_path) if points_path else Path(project["stage2_bad_points"])
    rows = _load_bad_points(path)
    if not rows:
        raise SystemExit(f"no bad points listed in {path}")
    _check_any_scheduler(project)
    specs = _stage2_specs(root, project)
    by_tag = {_coord_folder_tag(spec.coords): spec for spec in specs}
    targets = []
    problems = []
    seen = set()
    for coord in rows:
        tag = _coord_folder_tag(coord)
        spec = by_tag.get(tag)
        if spec is None:
            problems.append(f"{coord!r}: not found in stage2")
            continue
        if spec.pid in seen:
            continue
        seen.add(spec.pid)
        targets.append(spec)
    if problems:
        raise SystemExit(
            "bad point CSV has unmatched rows: " + "; ".join(problems[:10])
        )
    if dry_run:
        for spec in targets:
            print(f"[dry-run] {spec.pid} -> {relative_path(root, spec.point_dir)}")
        return 0

    job_queue = str(project.get("job_queue", "serial"))
    job_cores = int(project.get("job_cores", 8))
    for spec in targets:
        task.purge_point(spec.point_dir, keep=("task.json", "point.inp"))
        task.clear_status(spec.point_dir)
        task.write_job_script(
            spec.point_dir, spec.pid, root, job_queue=job_queue, job_cores=job_cores
        )
        data = task.load_task(spec.point_dir) or {}
        data.pop("stale", None)
        data.pop("failure_recorded", None)
        data.pop("failure_recorded_utc", None)
        data.update(
            status="pending",
            active=True,
            attempt=0,
            parent=None,
            donors=[],
            fresh=False,
            reuse_wfu=False,
            retry_utc=_utc_now(),
        )
        task.save_task(spec.point_dir, data)
        _remove_queue_pid(Path(project["state_dir"]), spec.pid)
    print(f"reset {len(targets)} bad stage2 point(s) from {path}")
    if not submit:
        print("next: ./pesctl submit stage2")
        return 0
    return run_stage2(root, only_pids=seen)


def _parse_utc_ns(value):
    if not value:
        return 0
    text = str(value).strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return 0
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return int(parsed.timestamp() * 1_000_000_000)


def _format_utc_text(value):
    if not value:
        return "-"
    return str(value).replace("T", " ")[:19]


_STATUS_SCOPES = {"stage1": {"eq"}, "stage2": {"stage2"}}
_STATUS_ORDER = ("stage1", "stage2")


def _status_scopes(stage):
    if stage is None:
        return [(name, _STATUS_SCOPES[name]) for name in _STATUS_ORDER]
    if stage not in _STATUS_SCOPES:
        raise ValueError(f"unknown status stage: {stage}")
    return [(stage, _STATUS_SCOPES[stage])]


def _empty_status_counts():
    return {"total": 0, "done": 0, "failed": 0, "blocked": 0, "pending": 0}


def _status_counts(project, scopes):
    wanted = set()
    labels_by_stage = {}
    for label, stages in scopes:
        for stage in stages:
            wanted.add(stage)
            labels_by_stage.setdefault(stage, []).append(label)
    counts = {label: _empty_status_counts() for label, _stages in scopes}
    for point_dir in task.iter_task_dirs(Path(project["runs_dir"])):
        data = task.load_task(point_dir)
        if not data or not data.get("active", True):
            continue
        task_stage = data.get("stage", "")
        if task_stage not in wanted:
            continue
        state_name = _task_state(point_dir)
        for label in labels_by_stage.get(task_stage, []):
            bucket = counts[label]
            bucket["total"] += 1
            if state_name == "done":
                bucket["done"] += 1
            elif state_name == "failed":
                bucket["failed"] += 1
            elif state_name == "blocked":
                bucket["blocked"] += 1
            else:
                bucket["pending"] += 1
    return counts


def _progress_text(counts, width=30):
    total = int(counts["total"])
    finished = int(counts["done"] + counts["failed"] + counts["blocked"])
    ratio = (finished / total) if total else 0.0
    filled = max(0, min(width, int(round(ratio * width))))
    bar = "#" * filled + "-" * (width - filled)
    return (
        f"[{bar}] {finished}/{total} {ratio * 100:5.1f}%  "
        f"done={counts['done']} failed={counts['failed']} "
        f"blocked={counts['blocked']} pending={counts['pending']}"
    )


def _state_entries(project, stage):
    data = read_state(project, stage)
    return [(stage, data)] if data else []


def _print_scheduler(project, stage):
    entries = _state_entries(project, stage)
    if not entries:
        print("scheduler: idle")
        return
    state_dir = Path(project["state_dir"])
    for name, data in entries:
        stop = (
            workqueue.stop_requested(state_dir)
            if name == "stage2"
            else _stop_requested(project, name)
        )
        pid = data.get("scheduler_pid")
        alive = _pid_alive(pid) if pid else None
        status_label = data.get("status", "?")
        if alive is False and status_label in ("running", "stopping"):
            status_label = "stale"
        alive_text = "unknown" if alive is None else ("yes" if alive else "no")
        print(
            f"scheduler[{name}]: status={status_label} pid={pid or '-'} "
            f"alive={alive_text} run_id={data.get('run_id', '?')} "
            f"pools={len(data.get('pools', []))} "
            f"serial_jobs={len(data.get('serial_jobs', []))} "
            f"stop={'yes' if stop else 'no'} "
            f"updated={data.get('updated_utc', '-')}"
        )
        if alive is False:
            print(
                "  warning: scheduler process is not running; "
                "run `./pesctl stop --now` then submit the stage again"
            )


def _pool_number(pool_id, fallback):
    suffix = str(pool_id).rsplit("_", 1)[-1]
    try:
        return int(suffix)
    except ValueError:
        return fallback


def _running_pool_tasks(project, stage):
    running_dir = Path(project["state_dir"]) / "queue" / "running"
    if not running_dir.exists():
        return {}
    task_stage = stage
    found = {}
    for pool_dir in sorted(running_dir.iterdir()):
        if not pool_dir.is_dir():
            continue
        entries = []
        for path in pool_dir.rglob("*.task.json"):
            try:
                data = task.read_json(path)
            except (OSError, ValueError):
                continue
            if data.get("stage") != task_stage:
                continue
            entries.append((path, data))
        if entries:
            found[pool_dir.name] = entries
    return found


def _task_line(project, entry, index):
    _path, queue_data = entry
    task_dir = config.resolve_path(
        Path(project["_root"]), queue_data.get("task_dir", "")
    )
    data = task.load_task(task_dir) or {}
    pid = data.get("pid") or queue_data.get("pid") or "-"
    submitted = (
        data.get("submitted_utc") or queue_data.get("enqueued_utc") or ""
    )
    donors = data.get("donors") or queue_data.get("donors") or []
    parent = data.get("parent")
    if parent is None and donors:
        parent = donors[0].get("pid") if isinstance(donors[0], dict) else donors[0]
    return (
        f"    {index:02d} task={pid} submitted={_format_utc_text(submitted)} "
        f"parent={parent or 'fresh'}"
    )


def _print_pool_tasks(project, stage, limit=20):
    if stage != "stage2":
        return
    state = read_state(project, stage)
    state_pools = state.get("pools", [])
    state_by_id = {item.get("id"): item for item in state_pools}
    order = {
        item.get("id"): index
        for index, item in enumerate(state_pools, 1)
        if item.get("id")
    }
    running = _running_pool_tasks(project, stage)
    pool_ids = set(state_by_id) | set(running)
    if not pool_ids:
        return

    def sort_key(pool_id):
        return (_pool_number(pool_id, order.get(pool_id, 999)), str(pool_id))

    ready_count, queue_running = _queue_counts(Path(project["state_dir"]))
    print(f"queue: ready={ready_count} running={queue_running}")
    print("pools:")
    for pool_id in sorted(pool_ids, key=sort_key):
        number = order.get(pool_id) or _pool_number(pool_id, 0)
        pool_state = state_by_id.get(pool_id, {})
        jobid = pool_state.get("jobid", "-")
        job_state = lsf.job_stat(jobid) if jobid != "-" else ""
        entries = sorted(
            running.get(pool_id, []),
            key=lambda item: (
                str(item[1].get("enqueued_utc", "")),
                str(item[1].get("pid", "")),
            ),
        )
        print(
            f"  pool {number} jobid={jobid} state={job_state or '-'} "
            f"running={len(entries)}"
        )
        if not entries:
            print("    (no running tasks)")
            continue
        for index, entry in enumerate(entries[:limit], 1):
            print(_task_line(project, entry, index))
        if len(entries) > limit:
            print(f"    ... {len(entries) - limit} more")


def _print_serial_tasks(project, stage, limit=20):
    entries = _state_entries(project, stage)
    printed = False
    for name, data in entries:
        jobs = data.get("serial_jobs", [])
        if not jobs:
            continue
        if not printed:
            print("serial jobs:")
            printed = True
        print(f"  {name} running={len(jobs)}")
        for index, job in enumerate(jobs[:limit], 1):
            task_dir = config.resolve_path(
                Path(project["_root"]), job.get("task_dir", "")
            )
            task_data = task.load_task(task_dir) or {}
            pid = task_data.get("pid") or job.get("pid") or "-"
            submitted = (
                task_data.get("submitted_utc")
                or job.get("submitted_utc")
                or task_data.get("enqueued_utc")
                or ""
            )
            print(
                f"    {index:02d} jobid={job.get('jobid', '-')} task={pid} "
                f"submitted={_format_utc_text(submitted)}"
            )
        if len(jobs) > limit:
            print(f"    ... {len(jobs) - limit} more")


def status(root, stage=None, hp=False):
    root = Path(root)
    project = config.load_project(root)
    scopes = _status_scopes(stage)
    counts = _status_counts(project, scopes)
    print(f"project: {root}")
    if stage is None:
        print("progress:")
        for label, _stages in scopes:
            print(f"  {label:<8} {_progress_text(counts[label])}")
        return 0
    print(f"stage: {stage}")
    print(f"  {_progress_text(counts[stage])}")
    _print_scheduler(project, stage)
    if stage == "stage2":
        _print_pool_tasks(project, stage)
    elif stage == "stage1":
        _print_serial_tasks(project, stage)
    return 0


def stop(root, now=False, stage=None, hp=False):
    root = Path(root)
    project = config.load_project(root)
    state_dir = Path(project["state_dir"])
    state_dir.mkdir(parents=True, exist_ok=True)
    states = read_all_states(project)
    if stage is not None:
        states = [(path, data) for path, data in states if data.get("stage") == stage]
    if stage is None or stage == "stage2":
        workqueue.request_stop(state_dir)
    if stage is None or stage == "stage1":
        _request_stop(project, "stage1")
    killed = 0
    for _path, state in states:
        for pool in state.get("pools", []) + state.get("serial_jobs", []):
            jobid = pool.get("jobid")
            if not jobid:
                continue
            stat = lsf.job_stat(jobid)
            if now or stat in ("PEND", "PSUSP", "USUSP", "SSUSP", "WAIT"):
                if lsf.kill_job(jobid):
                    killed += 1
                    print(f"bkill jobid={jobid} state={stat or '?'}")
    target = f" stage={stage}" if stage is not None else " all stages"
    print(f"stop requested ({'now' if now else 'graceful'}){target}; killed={killed}")
    return 0


def clear_schedule(root, stage=None, hp=False):
    root = Path(root)
    project = config.load_project(root)
    _check_any_scheduler(project)
    state_dir = Path(project["state_dir"])
    if stage is None:
        state_paths = sorted(state_dir.glob("scheduler*.json"))
        stages = ["stage1", "stage2"]
    else:
        state_paths = [state_dir / f"scheduler_{_stage_key(stage)}.json"]
        stages = [stage]
    for name in stages:
        _clear_stop(project, name)
    if stage is None or stage == "stage2":
        workqueue.clear_stop(state_dir)
    removed_states = 0
    for path in state_paths:
        try:
            path.unlink()
            removed_states += 1
        except FileNotFoundError:
            pass
    log_dir = Path(project["logs_dir"])
    removed_logs = 0
    for path in [log_dir / "scheduler.log"] + sorted(log_dir.glob("run_*")):
        try:
            path.unlink()
            removed_logs += 1
        except FileNotFoundError:
            pass
    print(
        f"cleared schedule for {stage or 'all stages'}: "
        f"stages={','.join(stages)} state_files={removed_states} "
        f"log_files={removed_logs}"
    )
    return 0


def reset(root, target):
    root = Path(root)
    project = config.load_project(root)
    runs_dir = Path(project["runs_dir"])
    point_dir = None
    if Path(target).exists() and (Path(target) / "task.json").exists():
        point_dir = Path(target).resolve()
    else:
        for candidate in task.iter_task_dirs(runs_dir):
            data = task.load_task(candidate)
            if data and data.get("pid") == target:
                point_dir = candidate
                break
    if point_dir is None:
        raise SystemExit(f"task not found: {target}")
    data = task.load_task(point_dir) or {}
    attempt = int(data.get("attempt", 0)) + 1
    task.archive_attempt(
        point_dir,
        attempt,
        archive_wfu=bool(project.get("archive_wfu", True)),
        archive_tmp=bool(project.get("archive_tmp", True)),
    )
    task.clear_status(point_dir)
    data.pop("stale", None)
    data.pop("failure_recorded", None)
    data.pop("failure_recorded_utc", None)
    data.update(
        status="pending",
        active=True,
        attempt=0,
        parent=None,
        donors=[],
        fresh=False,
        reuse_wfu=False,
    )
    task.save_task(point_dir, data)
    _remove_queue_pid(Path(project["state_dir"]), data.get("pid"))
    print(f"reset {data.get('pid')} in {point_dir}")
    return 0
