from __future__ import annotations

from dataclasses import dataclass
from math import cos, radians, sin, sqrt
from typing import Mapping


@dataclass(frozen=True)
class Coord:
    r: float
    R: float
    theta: float


def fmt_r(value: float) -> str:
    return f"{float(value):.2f}"


def fmt_R(value: float) -> str:
    return f"{float(value):.2f}"


def fmt_theta(value: float) -> str:
    return f"{float(value):.2f}"


def _rounded(value: float, ndigits: int) -> float:
    value = round(float(value), ndigits)
    return 0.0 if value == 0 else value


def coord_key(coord: Coord, ndigits: int = 8) -> tuple[float, float, float]:
    return (
        _rounded(coord.r, ndigits),
        _rounded(coord.R, ndigits),
        _rounded(coord.theta, ndigits),
    )


def coords_close(a: Coord, b: Coord, tol: float = 1e-8) -> bool:
    return (
        abs(float(a.r) - float(b.r)) <= tol
        and abs(float(a.R) - float(b.R)) <= tol
        and abs(float(a.theta) - float(b.theta)) <= tol
    )


def _scale(scales: Mapping[str, float], key: str) -> float:
    value = 1.0 if scales is None else scales.get(key, 1.0)
    try:
        value = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"scale for {key!r} is not numeric: {value!r}") from exc
    if value <= 0:
        raise ValueError(f"scale for {key!r} must be positive, got {value!r}")
    return value


def distance(a: Coord, b: Coord, scales: Mapping[str, float]) -> float:
    dr = float(a.r) - float(b.r)
    dR = float(a.R) - float(b.R)
    dtheta = float(a.theta) - float(b.theta)
    return sqrt(
        (dr / _scale(scales, "r")) ** 2
        + (dR / _scale(scales, "R")) ** 2
        + (dtheta / _scale(scales, "theta")) ** 2
    )


def bond_lengths(coord: Coord) -> tuple[float, float, float]:
    r = float(coord.r)
    R = float(coord.R)
    angle = radians(float(coord.theta))
    cos_theta = cos(angle)
    r_half = r / 2.0
    no1 = sqrt(
        R * R + r_half * r_half + R * r * cos_theta
    )
    no2 = sqrt(
        R * R + r_half * r_half - R * r * cos_theta
    )
    return r, no1, no2


def min_bond_length(coord: Coord) -> float:
    return min(bond_lengths(coord))


def valid_geometry(coord: Coord, min_bond: float = 0.6) -> bool:
    return min_bond_length(coord) >= float(min_bond)


def validate_coord(coord: Coord) -> Coord:
    r = float(coord.r)
    R = float(coord.R)
    theta = float(coord.theta)
    if not (r > 0):
        raise ValueError(f"r must be > 0, got {r!r}")
    if not (R >= 0):
        raise ValueError(f"R must be >= 0, got {R!r}")
    if not (0 <= theta <= 180):
        raise ValueError(f"theta must be in [0, 180], got {theta!r}")
    return coord


def coord_tag(coord: Coord) -> str:
    return (
        f"r_{fmt_r(coord.r)}_R_{fmt_R(coord.R)}"
        f"_th_{fmt_theta(coord.theta)}"
    )


def coord_to_dict(coord: Coord) -> dict:
    return {
        "r": float(coord.r),
        "R": float(coord.R),
        "theta": float(coord.theta),
    }


def coord_from_dict(data: Mapping) -> Coord:
    if not isinstance(data, Mapping):
        raise ValueError("coordinate data must be a mapping")
    missing = [key for key in ("r", "R", "theta") if key not in data]
    if missing:
        raise ValueError(
            "coordinate data missing " + ", ".join(repr(key) for key in missing)
        )
    try:
        coord = Coord(
            r=float(data["r"]),
            R=float(data["R"]),
            theta=float(data["theta"]),
        )
    except (TypeError, ValueError) as exc:
        raise ValueError(f"invalid coordinate data: {dict(data)!r}") from exc
    return validate_coord(coord)
