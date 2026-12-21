from __future__ import annotations

import hashlib
import csv
import fcntl
import json
import os
import re
import shlex
import shutil
import tempfile
import warnings
from datetime import datetime, timezone
from pathlib import Path

from . import tables, template
from .config import relative_path


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _utc_stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def _write_text_atomic(path: Path, text: str) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent)
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def write_json_atomic(path, data) -> None:
    text = json.dumps(data, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    _write_text_atomic(Path(path), text)


def read_json(path) -> dict:
    with Path(path).open("r", encoding="utf-8") as handle:
        return json.load(handle)


def _coord_to_dict(coords) -> dict:
    from .coordinates import coord_to_dict

    return coord_to_dict(coords)


def _coord_values(coords) -> dict:
    return _coord_to_dict(coords)


def _same_coords(existing: dict, new: dict) -> bool:
    if not isinstance(existing, dict):
        return False
    for key in ("r", "R", "theta"):
        if key not in existing or key not in new:
            return False
        try:
            if abs(float(existing[key]) - float(new[key])) > 1e-9:
                return False
        except (TypeError, ValueError):
            if existing[key] != new[key]:
                return False
    return True


def _job_name(pid: str) -> str:
    text = re.sub(r"[^A-Za-z0-9_]+", "_", str(pid)).strip("_")
    return text or "no2"


def _job_script(
    pid: str,
    task_dir: Path,
    project_root: Path,
    queue: str,
    cores: int,
) -> str:
    task_dir = Path(task_dir).resolve()
    project_root = Path(project_root).resolve()
    relative_root = shlex.quote(os.path.relpath(project_root, task_dir))
    return f"""#!/bin/bash
#BSUB -J {_job_name(pid)}
#BSUB -q {queue}
#BSUB -n {int(cores)}
#BSUB -o job_%J.out
#BSUB -e job_%J.err

TASK_DIR="$(pwd)"
PROJECT_ROOT="$(cd "$TASK_DIR"/{relative_root} && pwd)"
cd "$TASK_DIR"
echo "Task started on $(hostname) at $(date)"
export PYTHONPATH="$PROJECT_ROOT${{PYTHONPATH:+:$PYTHONPATH}}"
python3 -m no2pes.point_runner --task-dir "$TASK_DIR" --project-root "$PROJECT_ROOT" --task-cores {int(cores)}
rc=$?
echo "Task completed at $(date) rc=$rc"
exit $rc
"""


def write_job_script(
    point_dir: Path,
    pid: str,
    project_root: Path,
    job_queue: str = "serial",
    job_cores: int = 8,
) -> Path:
    point_dir = Path(point_dir)
    job_path = point_dir / "job.sh"
    _write_text_atomic(
        job_path,
        _job_script(pid, point_dir, project_root, job_queue, job_cores),
    )
    job_path.chmod(0o755)
    return job_path


def render_input(template_path: Path, coords):
    return template.render_template(template_path, coords.r, coords.R, coords.theta)


def overwrite_input(point_dir: Path, template_path: Path, coords):
    rendered, template_sha256, input_sha256 = render_input(
        template_path, coords
    )
    _write_text_atomic(Path(point_dir) / "point.inp", rendered)
    return rendered, template_sha256, input_sha256


def create_task(
    point_dir: Path,
    template_path: Path,
    pid: str,
    stage: str,
    coords,
    project_root: Path,
    force: bool = False,
    job_queue: str = "serial",
    job_cores: int = 8,
) -> dict:
    point_dir = Path(point_dir)
    template_path = Path(template_path)
    project_root = Path(project_root)
    if not template_path.exists():
        raise FileNotFoundError(str(template_path))

    point_dir.mkdir(parents=True, exist_ok=True)
    coords_dict = _coord_values(coords)
    rendered, template_sha256, input_sha256 = template.render_template(
        template_path, coords.r, coords.R, coords.theta
    )

    existing = load_task(point_dir)
    if existing is not None:
        existing_coords = existing.get("coords", {})
        if not _same_coords(existing_coords, coords_dict):
            if not force:
                raise RuntimeError(
                    f"task in {point_dir} already has different coordinates"
                )
        else:
            status = existing.get("status", "pending")
            if is_done(point_dir):
                status = "done"
            elif (point_dir / "FAILED").exists():
                status = "failed"
            data = {
                "pid": pid,
                "stage": stage,
                "coords": coords_dict,
                "input": "point.inp",
                "input_sha256": input_sha256,
                "template": relative_path(project_root, template_path),
                "template_sha256": template_sha256,
                "created_utc": existing.get("created_utc", utc_now()),
                "active": existing.get("active", True),
                "status": status,
                "parent": existing.get("parent"),
                "donors": existing.get("donors", []),
                "attempt": existing.get("attempt", 0),
                "reuse_wfu": existing.get("reuse_wfu", False),
            }
            if existing.get("upgrade_utc"):
                data["upgrade_utc"] = existing["upgrade_utc"]
            old_sha = existing.get("input_sha256")
            if old_sha and old_sha != input_sha256:
                data["stale"] = True
                warnings.warn(
                    f"rendered input changed for {point_dir}; marking task stale",
                    RuntimeWarning,
                    stacklevel=2,
                )
            elif existing.get("stale"):
                data["stale"] = True
            _write_text_atomic(point_dir / "point.inp", rendered)
            write_job_script(
                point_dir, pid, project_root, job_queue, job_cores
            )
            save_task(point_dir, data)
            return data

    data = {
        "pid": pid,
        "stage": stage,
        "coords": coords_dict,
        "input": "point.inp",
        "input_sha256": input_sha256,
        "template": relative_path(project_root, template_path),
        "template_sha256": template_sha256,
        "created_utc": utc_now(),
        "active": True,
        "status": "pending",
        "parent": None,
        "donors": [],
        "attempt": 0,
    }
    _write_text_atomic(point_dir / "point.inp", rendered)
    write_job_script(
        point_dir, pid, project_root, job_queue, job_cores
    )
    save_task(point_dir, data)
    return data


def load_task(point_dir: Path) -> dict | None:
    path = Path(point_dir) / "task.json"
    if not path.exists():
        return None
    return read_json(path)


def save_task(point_dir: Path, data: dict) -> None:
    write_json_atomic(Path(point_dir) / "task.json", data)


def iter_task_dirs(runs_dir: Path) -> list[Path]:
    runs_dir = Path(runs_dir)
    if not runs_dir.exists():
        return []
    dirs = set()
    for path in runs_dir.rglob("task.json"):
        if not path.is_file():
            continue
        if "_upgrade_backup" in path.parts:
            continue
        dirs.add(path.parent)
    return sorted(dirs)


def is_done(point_dir: Path) -> bool:
    path = Path(point_dir) / "DONE"
    try:
        return path.is_file() and path.stat().st_size > 0
    except OSError:
        return False


def read_done(point_dir: Path) -> dict | None:
    path = Path(point_dir) / "DONE"
    if not path.is_file() or path.stat().st_size == 0:
        return None
    return read_json(path)


def purge_point(point_dir: Path, keep=("task.json", "point.inp")) -> int:
    point_dir = Path(point_dir)
    keep_set = {str(name) for name in keep}
    removed = 0
    for entry in sorted(point_dir.iterdir()):
        if entry.name in keep_set:
            continue
        if entry.is_dir() and not entry.is_symlink():
            shutil.rmtree(entry, ignore_errors=True)
        else:
            try:
                entry.unlink()
            except FileNotFoundError:
                continue
        removed += 1
    return removed


def write_done(point_dir: Path, data: dict) -> None:
    write_json_atomic(Path(point_dir) / "DONE", data)


def write_failed(point_dir: Path, data: dict) -> None:
    write_json_atomic(Path(point_dir) / "FAILED", data)


def record_failed_point(project: dict, point_dir: Path, attempt=None, reason="", max_attempts=None) -> None:
    """Append a terminal failed point to data/failed_points.csv.

    The file is append-only during normal runs and is never cleared by
    scheduler restarts or pesctl clear. Delete it manually if desired.
    """
    point_dir = Path(point_dir)
    data = load_task(point_dir) or {}
    coords = data.get("coords")
    if not isinstance(coords, dict):
        return
    try:
        r = float(coords["r"])
        R = float(coords["R"])
        theta = float(coords["theta"])
    except (KeyError, TypeError, ValueError):
        return

    root = Path(project.get("_root") or project.get("runs_dir", "."))
    if not root.is_absolute():
        root = root.resolve()
    data_dir = project.get("data_dir")
    if data_dir:
        path = Path(data_dir)
        if not path.is_absolute():
            path = root / path
    else:
        path = root / "data"
    path = path / "failed_points.csv"

    row = {
        "time_utc": utc_now(),
        "pid": data.get("pid", point_dir.name),
        "stage": data.get("stage", ""),
        "attempt": "" if attempt is None else int(attempt),
        "max_attempts": "" if max_attempts is None else int(max_attempts),
        "r": f"{r:.10f}",
        "R": f"{R:.10f}",
        "theta": f"{theta:.10f}",
        "reason": str(reason or ""),
    }
    fieldnames = [
        "time_utc",
        "pid",
        "stage",
        "attempt",
        "max_attempts",
        "r",
        "R",
        "theta",
        "reason",
    ]
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a+", encoding="utf-8", newline="") as handle:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            try:
                handle.seek(0, os.SEEK_END)
                if handle.tell() == 0:
                    writer = csv.DictWriter(handle, fieldnames=fieldnames)
                    writer.writeheader()
                writer = csv.DictWriter(handle, fieldnames=fieldnames)
                writer.writerow(row)
                handle.flush()
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    except OSError:
        # Failure logging must never hide the original task failure.
        pass


def remove_tabs(point_dir: Path) -> None:
    point_dir = Path(point_dir)
    for name in ("2ap.tab", "2app.tab"):
        try:
            (point_dir / name).unlink()
        except FileNotFoundError:
            pass


def clear_status(point_dir: Path) -> None:
    point_dir = Path(point_dir)
    for name in ("DONE", "FAILED"):
        path = point_dir / name
        try:
            path.unlink()
        except FileNotFoundError:
            pass


_RESIDUE_PATTERNS = (
    "*.wfu.failed",
    "point.out.*",
    "point.out_*",
    "job.out.*",
    "job.err.*",
)


def cleanup_residue(point_dir: Path) -> list[Path]:
    point_dir = Path(point_dir)
    removed = []
    for pattern in _RESIDUE_PATTERNS:
        for path in point_dir.glob(pattern):
            try:
                if path.is_dir():
                    shutil.rmtree(path, ignore_errors=True)
                else:
                    path.unlink()
            except OSError:
                continue
            removed.append(path)
    return removed


def archive_attempt(
    point_dir: Path,
    attempt: int,
    keep_wfu: bool = False,
    archive_wfu: bool = True,
    archive_tmp: bool = True,
) -> Path | None:
    point_dir = Path(point_dir)
    cleanup_residue(point_dir)
    names = [
        "2ap.tab",
        "2app.tab",
        "no2.wfu",
        "point.out",
        "job.out",
        "job.err",
        "tmp",
    ]
    if keep_wfu:
        names.remove("no2.wfu")
    elif not archive_wfu:
        names.remove("no2.wfu")
        try:
            (point_dir / "no2.wfu").unlink()
        except FileNotFoundError:
            pass
    if not archive_tmp:
        names.remove("tmp")
        tmp_path = point_dir / "tmp"
        if tmp_path.is_dir():
            shutil.rmtree(tmp_path, ignore_errors=True)
        else:
            try:
                tmp_path.unlink()
            except FileNotFoundError:
                pass
    existing = [name for name in names if (point_dir / name).exists()]
    if not existing:
        return None

    archive_root = point_dir / "archive"
    target = archive_root / f"attempt_{int(attempt):03d}"
    if target.exists():
        target = archive_root / f"attempt_{int(attempt):03d}_{_utc_stamp()}"
        counter = 1
        while target.exists():
            target = archive_root / (
                f"attempt_{int(attempt):03d}_{_utc_stamp()}_{counter}"
            )
            counter += 1
    target.mkdir(parents=True, exist_ok=True)

    moved = False
    for name in existing:
        source = point_dir / name
        destination = target / name
        if destination.exists():
            if destination.is_dir():
                shutil.rmtree(str(destination))
            else:
                destination.unlink()
        shutil.move(str(source), str(destination))
        moved = True
    return target if moved else None


def verify_outputs(
    point_dir: Path, n_ap: int | None = None, n_app: int | None = None
) -> tuple[bool, str]:
    point_dir = Path(point_dir)
    for name in ("no2.wfu", "2ap.tab", "2app.tab"):
        path = point_dir / name
        if not path.is_file():
            return False, f"{name} is missing"
        try:
            if path.stat().st_size == 0:
                return False, f"{name} is empty"
        except OSError as exc:
            return False, f"{name}: {exc}"
    try:
        tables.parse_table(point_dir / "2ap.tab", n_ap)
    except Exception as exc:
        return False, f"2ap.tab: {exc}"
    try:
        tables.parse_table(point_dir / "2app.tab", n_app)
    except Exception as exc:
        return False, f"2app.tab: {exc}"
    return True, ""


def set_active(point_dir: Path, active: bool) -> dict | None:
    data = load_task(point_dir)
    if data is None:
        return None
    data["active"] = bool(active)
    save_task(point_dir, data)
    return data


def update_task(point_dir: Path, **fields) -> dict | None:
    data = load_task(point_dir)
    if data is None:
        return None
    data.update(fields)
    save_task(point_dir, data)
    return data
