from __future__ import annotations

import shutil
import warnings
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from .config import load_yaml, resolve_path
from .coordinates import (
    Coord,
    coord_from_dict,
    coord_key,
    fmt_R,
    fmt_r,
    fmt_theta,
    valid_geometry,
    validate_coord,
)


@dataclass(frozen=True)
class TaskSpec:
    pid: str
    stage: str
    coords: Coord
    point_dir: Path
    active: bool = True


_AXES = ("r", "R", "theta")


def _rounded(value: float) -> float:
    value = round(float(value), 8)
    return 0.0 if value == 0 else value


def _as_float(value, label: str) -> float:
    try:
        return float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{label} is not numeric: {value!r}") from exc


def load_lines(root: Path, path: str = "config/lines.yaml") -> dict:
    root = Path(root)
    target = resolve_path(root, path)
    if not target.exists():
        raise FileNotFoundError(f"lines file not found: {target}")
    data = load_yaml(target)
    if not isinstance(data, Mapping):
        raise ValueError(f"lines file must contain a mapping: {target}")
    return dict(data)


def validate_lines(lines: dict, project: dict) -> dict:
    if not isinstance(lines, Mapping):
        raise ValueError("lines must be a mapping")
    project = {} if project is None else project
    if not isinstance(project, Mapping):
        raise ValueError("project must be a mapping")

    raw_equilibrium = lines.get("equilibrium")
    if raw_equilibrium is None:
        raw_equilibrium = project.get("equilibrium")
    if raw_equilibrium is None:
        raise ValueError("lines has no equilibrium and project has no equilibrium")

    if isinstance(raw_equilibrium, Coord):
        equilibrium = validate_coord(raw_equilibrium)
    else:
        try:
            equilibrium = coord_from_dict(raw_equilibrium)
        except ValueError as exc:
            raise ValueError(f"invalid equilibrium: {exc}") from exc

    theta_range = project.get("theta_range", [0.0, 90.0])
    if (
        not isinstance(theta_range, Sequence)
        or isinstance(theta_range, (str, bytes))
        or len(theta_range) != 2
    ):
        raise ValueError(
            f"project theta_range must be a two-value sequence, got "
            f"{theta_range!r}"
        )
    theta_low = _as_float(theta_range[0], "theta_range lower bound")
    theta_high = _as_float(theta_range[1], "theta_range upper bound")
    if theta_low > theta_high:
        raise ValueError(
            f"project theta_range lower bound exceeds upper bound: "
            f"{theta_range!r}"
        )
    if not (theta_low <= float(equilibrium.theta) <= theta_high):
        raise ValueError(
            f"equilibrium theta {equilibrium.theta!r} is outside "
            f"theta_range [{theta_low}, {theta_high}]"
        )

    normalized = {"equilibrium": equilibrium}
    for axis in _AXES:
        values = lines.get(axis)
        if values is None:
            raise ValueError(f"lines is missing the {axis!r} array")
        if (
            not isinstance(values, Sequence)
            or isinstance(values, (str, bytes))
        ):
            raise ValueError(f"lines {axis!r} must be an array")
        if len(values) == 0:
            raise ValueError(f"lines {axis!r} array is empty")

        axis_values = []
        for index, value in enumerate(values):
            number = _as_float(value, f"lines {axis!r}[{index}]")
            if axis == "r" and not (number > 0):
                raise ValueError(f"lines r[{index}] must be > 0, got {number!r}")
            if axis == "R" and not (number >= 0):
                raise ValueError(f"lines R[{index}] must be >= 0, got {number!r}")
            if axis == "theta" and not (
                theta_low <= number <= theta_high
            ):
                raise ValueError(
                    f"lines theta[{index}] must be in "
                    f"[{theta_low}, {theta_high}], got {number!r}"
                )
            axis_values.append(_rounded(number))

        eq_value = _rounded(getattr(equilibrium, axis))
        if eq_value not in axis_values:
            axis_values.append(eq_value)
        normalized[axis] = sorted(set(axis_values))

    return normalized


def _grid_column_map(fields: list[str]) -> dict[str, int]:
    assigned: dict[str, int] = {}
    deferred: list[tuple[int, str]] = []

    for index, name in enumerate(fields):
        name = name.strip()
        if name == "r":
            if "r" in assigned:
                deferred.append((index, name))
            else:
                assigned["r"] = index
        elif name == "R":
            if "R" in assigned:
                deferred.append((index, name))
            else:
                assigned["R"] = index
        elif name.lower() == "theta":
            if "theta" in assigned:
                raise ValueError(f"grid header has duplicate theta column: {fields!r}")
            assigned["theta"] = index
        else:
            deferred.append((index, name))

    for index, name in deferred:
        lowered = name.lower()
        if lowered == "r":
            if "r" not in assigned:
                assigned["r"] = index
            elif "R" not in assigned:
                assigned["R"] = index
            else:
                raise ValueError(f"grid header has ambiguous r/R columns: {fields!r}")
        elif lowered == "theta":
            if "theta" in assigned:
                raise ValueError(f"grid header has duplicate theta column: {fields!r}")
            assigned["theta"] = index

    missing = [axis for axis in _AXES if axis not in assigned]
    if missing:
        raise ValueError(
            f"grid header {fields!r} is missing required column(s): "
            + ", ".join(missing)
        )
    return assigned


def load_points(
    path: Path,
    equilibrium: Coord | None = None,
    min_bond: float | None = None,
) -> list[Coord]:
    path = Path(path)
    if not path.exists():
        raise FileNotFoundError(str(path))

    columns: dict[str, int] | None = None
    coords: list[Coord] = []
    seen: set[tuple[float, float, float]] = set()
    r_zero_count = 0
    excluded_count = 0

    with path.open("r", encoding="utf-8") as handle:
        for lineno, raw_line in enumerate(handle, 1):
            text = raw_line.strip()
            if not text or text.startswith("#"):
                continue
            fields = text.split(",")
            if columns is None:
                columns = _grid_column_map(fields)
                continue

            required = max(columns.values())
            if len(fields) <= required:
                raise ValueError(
                    f"{path}:{lineno}: expected at least {required + 1} "
                    f"columns, got {len(fields)}"
                )
            try:
                r = float(fields[columns["r"]].strip())
                R = float(fields[columns["R"]].strip())
                theta = float(fields[columns["theta"]].strip())
            except ValueError as exc:
                raise ValueError(
                    f"{path}:{lineno}: invalid numeric grid row: {text!r}"
                ) from exc

            coord = Coord(r=r, R=R, theta=theta)
            try:
                validate_coord(coord)
            except ValueError as exc:
                raise ValueError(f"{path}:{lineno}: {exc}") from exc

            if coord.R == 0.0:
                canonical_theta = (
                    float(equilibrium.theta) if equilibrium is not None else 90.0
                )
                r_zero_count += 1
                coord = Coord(r=coord.r, R=0.0, theta=canonical_theta)

            if min_bond is not None and not valid_geometry(coord, min_bond):
                excluded_count += 1
                continue
            key = coord_key(coord)
            if key in seen:
                continue
            seen.add(key)
            coords.append(coord)

    if excluded_count:
        warnings.warn(
            f"{path}: excluded {excluded_count} point(s) with a bond "
            f"shorter than {float(min_bond):g} A",
            stacklevel=2,
        )
    if r_zero_count:
        canonical_theta = (
            float(equilibrium.theta) if equilibrium is not None else 90.0
        )
        warnings.warn(
            f"{path}: {r_zero_count} row(s) with R=0; "
            f"undefined theta set to {canonical_theta}",
            stacklevel=2,
        )
    return coords


def build_product_grid(lines: dict, project: dict) -> list[Coord]:
    normalized = validate_lines(lines, project)
    equilibrium = normalized["equilibrium"]
    min_bond = float(project.get("min_bond", 0.6))
    coords = []
    seen = set()
    excluded = 0
    for r_value in normalized["r"]:
        for R_value in normalized["R"]:
            for theta_value in normalized["theta"]:
                theta = (
                    float(equilibrium.theta)
                    if _rounded(R_value) == 0.0
                    else float(theta_value)
                )
                coord = Coord(
                    r=float(r_value),
                    R=float(R_value),
                    theta=float(theta),
                )
                if not valid_geometry(coord, min_bond):
                    excluded += 1
                    continue
                key = coord_key(coord)
                if key in seen:
                    continue
                seen.add(key)
                coords.append(coord)
    if excluded:
        warnings.warn(
            f"excluded {excluded} stage2 point(s) with a bond shorter than "
            f"{min_bond:g} A",
            stacklevel=2,
        )
    return coords


def format_points_csv(coords: list[Coord]) -> str:
    lines = ["r,R,theta"]
    for coord in coords:
        lines.append(
            f"{float(coord.r):.6f},{float(coord.R):.6f},"
            f"{float(coord.theta):.6f}"
        )
    return "\n".join(lines) + "\n"


def write_points_csv(path: Path, coords: list[Coord]) -> int:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(format_points_csv(coords), encoding="utf-8")
    return len(coords)


def ensure_stage2_file(
    root: Path, project: dict, path=None, rebuild: bool = False
):
    root = Path(root)
    path = Path(path or project["stage2"])
    if not path.is_absolute():
        path = root / path
    lines_path = root / "config" / "lines.yaml"
    stale = (
        path.exists()
        and lines_path.exists()
        and lines_path.stat().st_mtime > path.stat().st_mtime
    )
    if not (rebuild or not path.exists() or stale):
        return path, False, None
    lines = load_lines(root)
    coords = build_product_grid(lines, project)
    if path.exists():
        shutil.copy2(path, path.with_name(path.name + ".bak"))
    write_points_csv(path, coords)
    return path, True, len(coords)


def _coord_tag(coord: Coord) -> str:
    return (
        f"r_{fmt_r(coord.r)}_R_{fmt_R(coord.R)}"
        f"_th_{fmt_theta(coord.theta)}"
    )


def _pid_tag(coord: Coord) -> str:
    return (
        f"r{fmt_r(coord.r)}_R{fmt_R(coord.R)}"
        f"_th{fmt_theta(coord.theta)}"
    )


def build_stage1_specs(root: Path, project: dict, lines: dict) -> list[TaskSpec]:
    root = Path(root)
    normalized = validate_lines(lines, project)
    equilibrium = normalized["equilibrium"]
    return [
        TaskSpec(
            pid="eq",
            stage="eq",
            coords=equilibrium,
            point_dir=root / "runs" / "stage1" / "eq",
        )
    ]


def build_stage2_specs(
    root: Path,
    project: dict,
    points_path: str | None = None,
) -> list[TaskSpec]:
    root = Path(root)
    project = {} if project is None else dict(project)
    configured = (
        points_path
        if points_path is not None
        else project.get("stage2", "config/stage2.csv")
    )
    target = resolve_path(root, configured)
    lines = load_lines(root)
    equilibrium = validate_lines(lines, project)["equilibrium"]
    try:
        coords = load_points(
            target,
            equilibrium=equilibrium,
            min_bond=float(project.get("min_bond", 0.6)),
        )
    except FileNotFoundError as exc:
        raise ValueError(f"stage2 points file not found: {target}") from exc
    if not coords:
        raise ValueError(f"stage2 points file has no data rows: {target}")

    runs_dir = root / "runs"
    specs = []
    seen = set()
    seen_dirs: dict[str, Coord] = {}
    for coord in coords:
        key = coord_key(coord)
        if key in seen:
            continue
        seen.add(key)
        tag = _coord_tag(coord)
        previous = seen_dirs.get(tag)
        if previous is not None and coord_key(previous) != key:
            raise ValueError(
                "two stage2 coordinates map to the same 2-decimal folder "
                f"{tag}: {previous!r} and {coord!r}"
            )
        seen_dirs[tag] = coord
        specs.append(
            TaskSpec(
                pid=f"stage2_{_pid_tag(coord)}",
                stage="stage2",
                coords=coord,
                point_dir=runs_dir / "stage2" / tag,
            )
        )
    return specs
