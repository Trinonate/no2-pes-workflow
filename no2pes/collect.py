import json
import math
from dataclasses import dataclass, field
from pathlib import Path

from .tables import parse_table

HARTREE_TO_EV = 27.211386245988

STAGE_RANK = {
    "eq": 0,
    "stage2": 1,
}


@dataclass
class PointRow:
    pid: str
    stage: str
    r: float
    R: float
    theta: float
    ap: list
    app: list
    point_dir: Path
    warnings: list = field(default_factory=list)


_STAGE_GROUPS = {
    "stage1": {"eq"},
    "stage2": {"stage2"},
}


def _normalize_stages(stages):
    if stages is None:
        return None
    if isinstance(stages, str):
        items = [item.strip() for item in stages.split(",") if item.strip()]
    else:
        items = list(stages)
    if any(str(item).lower() == "all" for item in items):
        return None
    selected = set()
    for item in items:
        key = str(item)
        group = _STAGE_GROUPS.get(key)
        if group is not None:
            selected.update(group)
        else:
            selected.add(key)
    return selected


def _read_json(path):
    with Path(path).open("r", encoding="utf-8") as handle:
        return json.load(handle)


def discover_tasks(runs_dir, stages=None, include_inactive=False):
    runs_dir = Path(runs_dir)
    selected = _normalize_stages(stages)
    found = []
    if not runs_dir.exists():
        return found
    for path in sorted(runs_dir.rglob("task.json")):
        if "_upgrade_backup" in path.parts:
            continue
        try:
            task = _read_json(path)
        except (OSError, ValueError, UnicodeDecodeError):
            continue
        if not isinstance(task, dict):
            continue
        stage = task.get("stage")
        if selected is not None and stage not in selected:
            continue
        if not include_inactive and not task.get("active", True):
            continue
        found.append((path, task))
    return found


def _task_coords(task):
    coords = task.get("coords")
    if not isinstance(coords, dict):
        coords = {}

    def value(key):
        if key in coords:
            return coords[key]
        if key in task:
            return task[key]
        if key == "r" and "roo" in task:
            return task["roo"]
        raise KeyError(key)

    return float(value("r")), float(value("R")), float(value("theta"))


def _sorted_energies(values):
    return sorted(
        values,
        key=lambda value: (isinstance(value, float) and math.isnan(value), value),
    )


def _read_symmetry(path, n_states, expected_R, pid, label, report, fill_nan):
    try:
        result = parse_table(path, n_states, expected_R=expected_R)
    except (FileNotFoundError, ValueError) as exc:
        report.append(f"{pid}: {label}: {exc}")
        if n_states is None:
            return ([] if fill_nan else None), 0
        return ([float("nan")] * n_states if fill_nan else None), 0

    energies = list(result.energies)
    if n_states is None:
        n_states = len(energies)
    if len(energies) < n_states:
        report.append(
            f"{pid}: {label}: expected {n_states} states, got {len(energies)}"
        )
        if not fill_nan:
            return None, result.numeric_rows
        energies.extend([float("nan")] * (n_states - len(energies)))

    if not math.isclose(result.R, expected_R, rel_tol=0.0, abs_tol=1e-5):
        report.append(
            f"{pid}: {label} R={result.R} does not match task R={expected_R}"
        )

    if result.numeric_rows > 1:
        report.append(
            f"{pid}: {label} has {result.numeric_rows} numeric rows; using last"
        )

    return energies[:n_states], result.numeric_rows


def collect_rows(
    runs_dir,
    stages=None,
    n_ap=None,
    n_app=None,
    preserve_state_order=False,
    fill_nan=False,
    include_inactive=False,
):
    runs_dir = Path(runs_dir)
    selected = _normalize_stages(stages)
    rows = []
    report = []

    if not runs_dir.exists():
        return rows, report

    for task_path in sorted(runs_dir.rglob("task.json")):
        if "_upgrade_backup" in task_path.parts:
            continue
        try:
            task = _read_json(task_path)
        except (OSError, ValueError, UnicodeDecodeError) as exc:
            report.append(f"{task_path}: invalid task.json: {exc}")
            continue
        if not isinstance(task, dict):
            report.append(f"{task_path}: task.json is not an object")
            continue

        stage = task.get("stage", "")
        if selected is not None and stage not in selected:
            continue
        if not include_inactive and not task.get("active", True):
            continue

        point_dir = task_path.parent
        pid = str(task.get("pid", point_dir.name))

        done_path = point_dir / "DONE"
        try:
            exists = done_path.exists()
            done_ok = done_path.is_file() and done_path.stat().st_size > 0
        except OSError:
            exists = False
            done_ok = False
        if not done_ok:
            if exists:
                message = f"{pid}: invalid DONE marker (empty or not a file): {done_path}"
            else:
                message = f"{pid}: missing DONE marker: {done_path}"
            report.append(message)
            if not fill_nan:
                continue

        try:
            r, R, theta = _task_coords(task)
        except (KeyError, TypeError, ValueError) as exc:
            report.append(f"{pid}: invalid coordinates in {task_path}: {exc}")
            continue

        ap, ap_rows = _read_symmetry(
            point_dir / "2ap.tab",
            n_ap,
            R,
            pid,
            "2ap.tab",
            report,
            fill_nan,
        )
        app, app_rows = _read_symmetry(
            point_dir / "2app.tab",
            n_app,
            R,
            pid,
            "2app.tab",
            report,
            fill_nan,
        )

        if ap is None or app is None:
            report.append(f"{pid}: incomplete tab data; point skipped")
            continue

        if not preserve_state_order:
            ap = _sorted_energies(ap)
            app = _sorted_energies(app)

        warnings = []
        if ap_rows > 1 or app_rows > 1:
            warnings.append("multiple tables")

        rows.append(
            PointRow(
                pid=pid,
                stage=stage,
                r=r,
                R=R,
                theta=theta,
                ap=ap,
                app=app,
                point_dir=point_dir,
                warnings=warnings,
            )
        )

    return rows, report


def _key(row, tolerance=8):
    return (
        round(row.r, tolerance),
        round(row.R, tolerance),
        round(row.theta, tolerance),
    )


def deduplicate(rows, mode, report):
    if mode == "none":
        return rows
    if mode not in ("stage", "first", "last"):
        raise ValueError(f"unknown deduplicate mode: {mode}")

    kept = {}
    for row in rows:
        key = _key(row)
        if key not in kept:
            kept[key] = row
            continue
        old = kept[key]
        if mode == "first":
            chosen = old
        elif mode == "last":
            chosen = row
        else:
            old_rank = STAGE_RANK.get(old.stage, 0)
            new_rank = STAGE_RANK.get(row.stage, 0)
            chosen = row if new_rank >= old_rank else old
        report.append(
            f"duplicate coordinate r={row.r} R={row.R} theta={row.theta}: "
            f"kept {chosen.pid}, dropped {old.pid if chosen is row else row.pid}"
        )
        kept[key] = chosen
    return list(kept.values())


def sort_rows(rows, mode):
    if mode == "none":
        return rows
    if mode == "theta,R,r":
        return sorted(rows, key=lambda row: (row.theta, row.R, row.r))
    if mode in (None, "r,R,theta"):
        return sorted(rows, key=lambda row: (row.r, row.R, row.theta))
    raise ValueError(f"unknown sort mode: {mode}")


def mirror_theta(rows, report):
    existing = {_key(row) for row in rows}
    mirrored = []
    for row in rows:
        theta = 180.0 - row.theta
        key = (round(row.r, 8), round(row.R, 8), round(theta, 8))
        if 0.0 < row.theta < 180.0 and key not in existing:
            mirrored.append(
                PointRow(
                    pid=f"{row.pid}_mirror",
                    stage=row.stage,
                    r=row.r,
                    R=row.R,
                    theta=theta,
                    ap=list(row.ap),
                    app=list(row.app),
                    point_dir=row.point_dir,
                    warnings=list(row.warnings),
                )
            )
            existing.add(key)
    if mirrored:
        report.append(f"mirrored {len(mirrored)} rows to theta=180-theta")
    return rows + mirrored


def state_labels(n_ap, n_app):
    labels = [f"{index}a'" for index in range(1, int(n_ap) + 1)]
    labels.extend(
        f"{index}a''" for index in range(1, int(n_app) + 1)
    )
    return labels


def _state_counts(rows):
    n_ap = max((len(row.ap) for row in rows), default=0)
    n_app = max((len(row.app) for row in rows), default=0)
    return n_ap, n_app


def _pad_states(values, count):
    result = list(values)
    if len(result) < count:
        result.extend([float("nan")] * (count - len(result)))
    return result[:count]


def format_csv(rows, unit, header=True):
    import csv
    import io

    unit_name = str(unit).lower()
    if unit_name not in ("hartree", "ev"):
        raise ValueError(f"unknown energy unit: {unit}")
    factor = HARTREE_TO_EV if unit_name == "ev" else 1.0
    n_ap, n_app = _state_counts(rows)

    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\n")
    if header:
        writer.writerow(
            ["r", "R", "theta"] + state_labels(n_ap, n_app)
        )
    for row in rows:
        values = [row.r, row.R, row.theta]
        values.extend(value * factor for value in _pad_states(row.ap, n_ap))
        values.extend(value * factor for value in _pad_states(row.app, n_app))
        writer.writerow([f"{value:.10f}" for value in values])
    return buffer.getvalue()


def render_output(rows, output_format, unit, header=True):
    if output_format == "csv":
        return format_csv(rows, unit, header=header)
    return format_output(rows, unit, header=header)


def collect_calculated_points(runs_dir):
    import json

    runs_dir = Path(runs_dir)
    root = runs_dir.parent
    rows = []
    if not runs_dir.exists():
        return rows
    for task_path in sorted(runs_dir.rglob("task.json")):
        if "_upgrade_backup" in task_path.parts:
            continue
        try:
            with task_path.open("r", encoding="utf-8") as handle:
                data = json.load(handle)
        except (OSError, ValueError, UnicodeDecodeError):
            continue
        if not isinstance(data, dict) or not data.get("active", True):
            continue
        point_dir = task_path.parent
        done_path = point_dir / "DONE"
        try:
            done_ok = done_path.is_file() and done_path.stat().st_size > 0
        except OSError:
            done_ok = False
        if not done_ok or not (point_dir / "no2.wfu").is_file():
            continue
        try:
            r, R, theta = _task_coords(data)
        except (KeyError, TypeError, ValueError):
            continue
        try:
            relative = point_dir.relative_to(root).as_posix()
        except ValueError:
            relative = point_dir.as_posix()
        rows.append(
            {
                "pid": data.get("pid", point_dir.name),
                "stage": data.get("stage", ""),
                "point_dir": relative,
                "r": r,
                "R": R,
                "theta": theta,
            }
        )
    return rows


def write_points_manifest(runs_dir, out_path):
    import csv

    rows = collect_calculated_points(runs_dir)
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    fieldnames = ["pid", "stage", "point_dir", "r", "R", "theta"]
    with out_path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames)
        writer.writeheader()
        for row in rows:
            writer.writerow(row)
    return len(rows)


def format_output(rows, unit, header=True):
    unit_name = str(unit).lower()
    if unit_name not in ("hartree", "ev"):
        raise ValueError(f"unknown energy unit: {unit}")
    factor = HARTREE_TO_EV if unit_name == "ev" else 1.0
    n_ap, n_app = _state_counts(rows)
    labels = state_labels(n_ap, n_app)

    lines = []
    if header:
        lines.append("# r R theta " + " ".join(labels))
    for row in rows:
        values = [row.r, row.R, row.theta]
        values.extend(value * factor for value in _pad_states(row.ap, n_ap))
        values.extend(value * factor for value in _pad_states(row.app, n_app))
        lines.append(" ".join(f"{value:.10f}" for value in values))
    return "\n".join(lines) + ("\n" if lines else "")
