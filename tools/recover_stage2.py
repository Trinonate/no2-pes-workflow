#!/usr/bin/env python3
"""Stage2 failure archive and targeted recomputation.

Commands:
    python3 tools/recover_stage2.py scan
    python3 tools/recover_stage2.py recalc [--file data/failed_points.csv]

`scan` records all active failed stage2 points in data/failed_points.csv,
including terminal failures and failures still waiting for retry.
`recalc` resets failed points sorted by attempt count, with terminal
failures first and waiting failures after, chooses nearest done donors,
and submits only those points with the normal stage2 pool scheduler.
"""

from __future__ import annotations

import argparse
import csv
import math
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from no2pes import config, grid, normalize, scheduler, task
from no2pes.config import relative_path
from no2pes.coordinates import Coord, coord_to_dict, fmt_R, fmt_r, fmt_theta


def _project(root):
    root = Path(root).resolve()
    return root, config.load_project(root)


def _stage_specs(root, project, points_path=None):
    path, _rebuilt, _count = grid.ensure_stage2_file(
        root, project, path=points_path
    )
    specs = grid.build_stage2_specs(root, project, str(path))
    stage1_specs = grid.build_stage1_specs(root, project, grid.load_lines(root))
    eq_spec = stage1_specs[0]
    return specs, eq_spec, path


def _coord_tag(coord):
    return (
        f"r_{fmt_r(coord.r)}_R_{fmt_R(coord.R)}"
        f"_th_{fmt_theta(coord.theta)}"
    )


def _max_attempts(project):
    return int(project.get("max_attempts", 2))


def _failed_marker(point_dir):
    path = Path(point_dir) / "FAILED"
    if not path.is_file():
        return {}
    try:
        data = task.read_json(path)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _task_attempt(point_dir, data):
    data = data or {}
    marker = _failed_marker(point_dir)
    attempts = []
    for value in (data.get("attempt"), marker.get("attempt")):
        if value is None or value == "":
            continue
        try:
            attempts.append(max(0, int(value)))
        except (TypeError, ValueError):
            continue
    return max(attempts) if attempts else 0


def _is_failed(point_dir, data):
    point_dir = Path(point_dir)
    if task.is_done(point_dir):
        return False
    if (point_dir / "FAILED").is_file():
        return True
    return str((data or {}).get("status", "")).lower() == "failed"


def _failure_reason(point_dir, data):
    marker = _failed_marker(point_dir)
    data = data or {}
    return str(
        marker.get("reason")
        or data.get("reason")
        or ""
    )


def _discover_failed(specs, max_attempts=2):
    discovered = []
    for spec in specs:
        data = task.load_task(spec.point_dir) or {}
        if not data.get("active", True):
            continue
        if not _is_failed(spec.point_dir, data):
            continue
        attempt = _task_attempt(spec.point_dir, data)
        discovered.append(
            {
                "spec": spec,
                "data": data,
                "attempt": attempt,
                "terminal": attempt >= int(max_attempts),
            }
        )
    return discovered


def _recorded_failure_keys(path):
    path = Path(path)
    keys = set()
    if not path.is_file():
        return keys
    try:
        with path.open("r", encoding="utf-8", newline="") as handle:
            for item in csv.DictReader(handle):
                pid = str(item.get("pid") or "").strip()
                attempt = str(item.get("attempt") or "").strip()
                if pid:
                    keys.add((pid, attempt))
    except OSError:
        return set()
    return keys


def _failure_key(spec, attempt):
    return (str(spec.pid), str(int(attempt)))


def _ensure_task_data(root, project, spec, data, attempt=None):
    data = dict(data or {})
    if data.get("coords") and data.get("pid"):
        return data
    point_dir = Path(spec.point_dir)
    point_dir.mkdir(parents=True, exist_ok=True)
    existing = task.load_task(point_dir)
    if existing is None:
        template = project.get("template")
        if template:
            try:
                data = task.create_task(
                    point_dir,
                    Path(template),
                    spec.pid,
                    spec.stage,
                    spec.coords,
                    root,
                    job_queue=str(project.get("job_queue", "serial")),
                    job_cores=int(project.get("job_cores", 8)),
                )
                if attempt is not None:
                    data["attempt"] = int(attempt)
                if _is_failed(point_dir, data):
                    data["status"] = "failed"
                task.save_task(point_dir, data)
                return data
            except (OSError, FileNotFoundError):
                pass
    data = dict(existing or data)
    data.setdefault("pid", spec.pid)
    data.setdefault("stage", spec.stage)
    data.setdefault("input", "point.inp")
    data.setdefault("active", True)
    data.setdefault("status", "failed" if _is_failed(point_dir, data) else "pending")
    data.setdefault("parent", None)
    data.setdefault("donors", [])
    data.setdefault("attempt", 0)
    if attempt is not None:
        data["attempt"] = int(attempt)
    data["coords"] = coord_to_dict(spec.coords)
    task.save_task(point_dir, data)
    return data


def _record_during_scan(root, project, spec, data, attempt, terminal):
    data = _ensure_task_data(root, project, spec, data, attempt=attempt)
    reason = _failure_reason(spec.point_dir, data)
    max_attempts = _max_attempts(project)
    if terminal:
        scheduler._record_terminal_failure(
            project,
            spec,
            attempt,
            reason,
        )
    else:
        if not (spec.point_dir / "FAILED").exists():
            task.write_failed(
                spec.point_dir,
                {
                    "pid": spec.pid,
                    "attempt": attempt,
                    "finished_utc": task.utc_now(),
                    "reason": reason,
                },
            )
        task.record_failed_point(
            project,
            spec.point_dir,
            attempt=attempt,
            reason=reason,
            max_attempts=max_attempts,
        )


def scan(root=ROOT):
    root, project = _project(root)
    specs, _eq, _path = _stage_specs(root, project)
    failed_path = Path(project["data_dir"]) / "failed_points.csv"
    recorded_keys = _recorded_failure_keys(failed_path)
    max_attempts = _max_attempts(project)
    count = 0
    discovered = _discover_failed(specs, max_attempts)
    for item in discovered:
        spec = item["spec"]
        data = item["data"]
        attempt = item["attempt"]
        terminal = attempt >= max_attempts
        key = _failure_key(spec, attempt)
        row_exists = key in recorded_keys

        if row_exists:
            if terminal and not data.get("failure_recorded"):
                task.update_task(
                    spec.point_dir,
                    failure_recorded=True,
                    failure_recorded_utc=task.utc_now(),
                )
            elif not terminal and data.get("failure_recorded"):
                task.update_task(spec.point_dir, failure_recorded=False)
            continue
        if data.get("failure_recorded"):
            task.update_task(spec.point_dir, failure_recorded=False)
            data["failure_recorded"] = False
            data.pop("failure_recorded_utc", None)

        _record_during_scan(root, project, spec, data, attempt, terminal)
        recorded_keys.add(key)
        count += 1
        label = "terminal" if terminal else "waiting"
        print(
            f"recorded {spec.pid} r={spec.coords.r} R={spec.coords.R} "
            f"theta={spec.coords.theta} attempt={attempt}/{max_attempts} "
            f"{label}"
        )
    print(
        f"scan complete: recorded={count} file={failed_path} "
        f"failed_total={len(discovered)}"
    )
    return 0


def _reset_task(root, project, spec, parent, donors):
    data = task.load_task(spec.point_dir) or {}
    _ensure_task_data(root, project, spec, data)
    if not (spec.point_dir / "point.inp").is_file():
        template = project.get("template")
        if template:
            task.overwrite_input(
                spec.point_dir, Path(template), spec.coords
            )
    task.purge_point(spec.point_dir, keep=("task.json", "point.inp"))
    task.clear_status(spec.point_dir)
    task.write_job_script(
        spec.point_dir,
        spec.pid,
        root,
        job_queue=str(project.get("job_queue", "serial")),
        job_cores=int(project.get("job_cores", 8)),
    )
    data = task.load_task(spec.point_dir) or {}
    for key in (
        "finished_utc",
        "started_utc",
        "submitted_utc",
        "submitted_ns",
        "enqueued_utc",
        "wall_seconds",
        "donor_used",
        "reason",
        "failure_recorded",
        "failure_recorded_utc",
        "retry_utc",
        "stale",
    ):
        data.pop(key, None)
    data.update(
        status="pending",
        active=True,
        attempt=0,
        parent=parent,
        donors=donors,
        fresh=False,
        reuse_wfu=False,
        retry_utc=task.utc_now(),
    )
    task.save_task(spec.point_dir, data)
    scheduler._remove_queue_pid(Path(project["state_dir"]), spec.pid)


def recalc(
    root=ROOT,
    points_path=None,
    cores=None,
    dry_run=False,
    submit=True,
    force=False,
):
    root, project = _project(root)
    max_attempts = _max_attempts(project)
    explicit = points_path is not None
    path = (
        Path(points_path)
        if explicit
        else Path(project["data_dir"]) / "failed_points.csv"
    )
    if explicit:
        rows = scheduler._load_bad_points(path)
        if not rows:
            raise SystemExit(f"no bad points listed in {path}")
    else:
        rows = (
            scheduler._load_bad_points(path)
            if path.is_file()
            else []
        )
    scheduler._check_any_scheduler(project)
    specs, eq_spec, _stage2_path = _stage_specs(root, project)
    by_tag = {_coord_tag(spec.coords): spec for spec in specs}
    targets_by_pid = {}
    seen = set()
    problems = []
    for coord in rows:
        tag = _coord_tag(coord)
        spec = by_tag.get(tag)
        if spec is None:
            problems.append(f"{coord}: not found in stage2")
            continue
        if spec.pid in seen:
            continue
        seen.add(spec.pid)
        if task.is_done(spec.point_dir) and not force:
            print(f"skip done: {spec.pid}")
            continue
        targets_by_pid[spec.pid] = spec
    if not explicit:
        for item in _discover_failed(specs, max_attempts):
            spec = item["spec"]
            if task.is_done(spec.point_dir) and not force:
                continue
            targets_by_pid.setdefault(spec.pid, spec)
    if problems:
        raise SystemExit("unmatched failed points: " + "; ".join(problems[:10]))
    targets = list(targets_by_pid.values())
    if not targets:
        print("no failed stage2 points need recalculation")
        return 0

    normalization, _eq = scheduler._stage2_normalization(root, project, specs)
    if not task.is_done(eq_spec.point_dir) or not (
        eq_spec.point_dir / "no2.wfu"
    ).is_file():
        raise SystemExit(
            "stage1 equilibrium is not done or has no no2.wfu: "
            f"{eq_spec.point_dir}"
        )
    target_pids = {spec.pid for spec in targets}
    done_specs = [eq_spec]
    done_specs.extend(
        spec for spec in specs
        if spec.pid not in target_pids
        and task.is_done(spec.point_dir)
        and (spec.point_dir / "no2.wfu").is_file()
    )
    index = scheduler._done_index(normalization, done_specs)
    eq_point = normalization.normalize(eq_spec.coords)

    def eq_distance(coord):
        point = normalization.normalize(coord)
        return math.sqrt(
            (point[0] - eq_point[0]) ** 2
            + (point[1] - eq_point[1]) ** 2
            + (point[2] - eq_point[2]) ** 2
        )

    donor_limit = max(1, int(project.get("donor_candidates", 3)))
    plans = []
    for spec in targets:
        data = task.load_task(spec.point_dir) or {}
        attempt = _task_attempt(spec.point_dir, data)
        terminal = attempt >= max_attempts
        nearest = index.nearest_normalized(
            normalization.normalize(spec.coords),
            k=donor_limit,
            exclude_pid=spec.pid,
        )
        if not nearest:
            raise SystemExit(f"{spec.pid}: no available done donor")
        donors = [
            {
                "pid": item[1].pid,
                "dir": relative_path(root, item[1].point_dir),
            }
            for item in nearest
        ]
        plans.append(
            {
                "terminal": terminal,
                "attempt": attempt,
                "eq_distance": eq_distance(spec.coords),
                "nearest_distance": nearest[0][0],
                "spec": spec,
                "donors": donors,
            }
        )
    plans.sort(
        key=lambda item: (
            0 if item["terminal"] else 1,
            -item["attempt"],
            item["eq_distance"],
            item["nearest_distance"],
            item["spec"].pid,
        )
    )

    for plan in plans:
        spec = plan["spec"]
        donors = plan["donors"]
        label = "terminal" if plan["terminal"] else "waiting"
        print(
            f"{'[dry-run] ' if dry_run else ''}reset {spec.pid} "
            f"attempt={plan['attempt']}/{max_attempts} {label} "
            f"parent={donors[0]['pid']} "
            f"dir={relative_path(root, spec.point_dir)}"
        )
        if dry_run:
            continue
        _reset_task(root, project, spec, donors[0]["pid"], donors)

    if dry_run:
        return 0
    if not submit:
        print("reset complete; run ./pesctl submit stage2 to continue")
        return 0
    return scheduler.run_stage2(
        root,
        cores=cores,
        only_pids=target_pids,
    )


def parse_args(argv=None):
    parser = argparse.ArgumentParser(
        description="Recover failed stage2 points"
    )
    parser.add_argument("--root", default=str(ROOT))
    sub = parser.add_subparsers(dest="command", required=True)

    p_scan = sub.add_parser("scan", help="scan and append failed stage2 points")
    p_scan.set_defaults(func=lambda args: scan(args.root))

    p_recalc = sub.add_parser("recalc", help="reset and recalculate failed points")
    p_recalc.add_argument("--file", default=None)
    p_recalc.add_argument("--cores", type=int, default=None)
    p_recalc.add_argument("--dry-run", action="store_true")
    p_recalc.add_argument("--no-submit", action="store_true")
    p_recalc.add_argument("--force", action="store_true")
    p_recalc.set_defaults(
        func=lambda args: recalc(
            args.root,
            points_path=args.file,
            cores=args.cores,
            dry_run=args.dry_run,
            submit=not args.no_submit,
            force=args.force,
        )
    )
    return parser.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
