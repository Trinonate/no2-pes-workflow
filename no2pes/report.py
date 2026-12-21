import csv
import json
from pathlib import Path

TIMING_FIELDS = [
    "pid",
    "stage",
    "active",
    "status",
    "attempt",
    "queue_seconds",
    "run_seconds",
    "wall_seconds",
    "donor_used",
    "pool_id",
    "worker_id",
    "finished_utc",
]

STATUS_FIELDS = [
    "pid",
    "stage",
    "active",
    "status",
    "attempt",
    "parent",
    "donors",
    "done",
]


def _read_json(path):
    with Path(path).open("r", encoding="utf-8") as handle:
        return json.load(handle)


def _read_json_optional(path):
    path = Path(path)
    if not path.is_file():
        return {}
    try:
        data = _read_json(path)
    except (OSError, ValueError, UnicodeDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _point_dirs(runs_dir):
    runs_dir = Path(runs_dir)
    if not runs_dir.exists():
        return []
    dirs = set()
    for name in ("task.json", "timing.json"):
        for path in runs_dir.rglob(name):
            if "_upgrade_backup" in path.parts:
                continue
            dirs.add(path.parent)
    return sorted(dirs, key=lambda path: str(path))


def _tasks(runs_dir):
    tasks = []
    for point_dir in _point_dirs(runs_dir):
        task = _read_json_optional(point_dir / "task.json")
        if task:
            tasks.append((point_dir, task))
    return tasks


def _first(mapping, keys, default=""):
    for key in keys:
        if key in mapping:
            return mapping[key]
    return default


def collect_timing(runs_dir):
    rows = []
    for point_dir in _point_dirs(runs_dir):
        task = _read_json_optional(point_dir / "task.json")
        timing = _read_json_optional(point_dir / "timing.json")
        status = timing.get("status")
        if status is None:
            status = task.get("status", "")
        rows.append(
            {
                "pid": task.get("pid") or point_dir.name,
                "stage": task.get("stage", ""),
                "active": bool(task.get("active", True)),
                "status": status,
                "attempt": _first(
                    task, ["attempt"], _first(timing, ["attempt"])
                ),
                "queue_seconds": _first(
                    timing, ["queue_seconds", "queue"], ""
                ),
                "run_seconds": _first(timing, ["run_seconds", "run"], ""),
                "wall_seconds": _first(timing, ["wall_seconds", "wall"], ""),
                "donor_used": _first(
                    timing, ["donor_used", "donor"], _first(task, ["donor_used"])
                ),
                "pool_id": _first(timing, ["pool_id"], _first(task, ["pool_id"])),
                "worker_id": _first(
                    timing, ["worker_id"], _first(task, ["worker_id"])
                ),
                "finished_utc": _first(
                    timing, ["finished_utc"], _first(task, ["finished_utc"])
                ),
            }
        )
    return rows


def _write_csv(out_path, fieldnames, rows):
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(
            handle, fieldnames=fieldnames, extrasaction="ignore"
        )
        writer.writeheader()
        writer.writerows(rows)
    return len(rows)


def write_timing_csv(runs_dir, out_path):
    rows = collect_timing(runs_dir)
    return _write_csv(out_path, TIMING_FIELDS, rows)


def _done_marker(point_dir):
    done_path = Path(point_dir) / "DONE"
    try:
        return done_path.is_file() and done_path.stat().st_size > 0
    except OSError:
        return False


def _donor_text(value):
    if isinstance(value, list):
        parts = []
        for entry in value:
            if isinstance(entry, dict):
                parts.append(str(entry.get("pid", "")))
            else:
                parts.append(str(entry))
        return ",".join(part for part in parts if part)
    return value


def write_status_csv(runs_dir, out_path):
    rows = []
    for point_dir, task in _tasks(runs_dir):
        rows.append(
            {
                "pid": task.get("pid", point_dir.name),
                "stage": task.get("stage", ""),
                "active": bool(task.get("active", True)),
                "status": task.get("status", ""),
                "attempt": task.get("attempt", ""),
                "parent": task.get("parent", ""),
                "donors": _donor_text(task.get("donors", "")),
                "done": _done_marker(point_dir),
            }
        )
    return _write_csv(out_path, STATUS_FIELDS, rows)


def _total(timing_rows, field):
    total = 0.0
    found = False
    for row in timing_rows:
        value = row.get(field, "")
        if value in ("", None):
            continue
        try:
            total += float(value)
        except (TypeError, ValueError):
            continue
        found = True
    return total, found


def summarize(runs_dir):
    tasks = [task for _, task in _tasks(runs_dir)]
    active_tasks = [task for task in tasks if task.get("active", True)]

    by_status = {}
    by_stage = {}
    for task in active_tasks:
        status = str(task.get("status", ""))
        stage = str(task.get("stage", ""))
        by_status[status] = by_status.get(status, 0) + 1
        by_stage[stage] = by_stage.get(stage, 0) + 1

    failed_pids = [
        task.get("pid", "")
        for task in tasks
        if str(task.get("status", "")).lower() == "failed"
    ]

    timing_rows = collect_timing(runs_dir)
    total_queue, queue_found = _total(timing_rows, "queue_seconds")
    total_run, run_found = _total(timing_rows, "run_seconds")
    total_wall, wall_found = _total(timing_rows, "wall_seconds")

    if wall_found:
        total_timing = total_wall
    elif run_found or queue_found:
        total_timing = total_run + total_queue
    else:
        total_timing = 0.0

    return {
        "total_tasks": len(tasks),
        "active_tasks": len(active_tasks),
        "total_active": len(active_tasks),
        "total_active_tasks": len(active_tasks),
        "by_status": by_status,
        "by_stage": by_stage,
        "status_counts": by_status,
        "stage_counts": by_stage,
        "active_by_status": by_status,
        "active_by_stage": by_stage,
        "total_queue_seconds": total_queue,
        "total_run_seconds": total_run,
        "total_wall_seconds": total_wall,
        "total_timing_seconds": total_timing,
        "total_timing": total_timing,
        "total_seconds": total_timing,
        "timing_seconds": total_timing,
        "failed_pids": failed_pids,
        "failed": failed_pids,
    }
