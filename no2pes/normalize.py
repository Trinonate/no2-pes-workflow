from __future__ import annotations

import csv
import json
import math
from dataclasses import dataclass
from pathlib import Path

from .coordinates import Coord, coord_from_dict


@dataclass(frozen=True)
class Normalization:
    r_min: float
    r_max: float
    R_min: float
    R_max: float
    theta_min: float
    theta_max: float

    @classmethod
    def from_coords(cls, coords):
        values = list(coords)
        if not values:
            raise ValueError("cannot normalize an empty coordinate set")
        rs = [float(coord.r) for coord in values]
        Rs = [float(coord.R) for coord in values]
        ts = [float(coord.theta) for coord in values]
        return cls(
            r_min=min(rs),
            r_max=max(rs),
            R_min=min(Rs),
            R_max=max(Rs),
            theta_min=min(ts),
            theta_max=max(ts),
        )

    def _scale(self, value, low, high):
        span = float(high) - float(low)
        if span <= 0:
            return 0.0
        return (float(value) - float(low)) / span

    def normalize(self, coord: Coord):
        return (
            self._scale(coord.r, self.r_min, self.r_max),
            self._scale(coord.R, self.R_min, self.R_max),
            self._scale(coord.theta, self.theta_min, self.theta_max),
        )

    def to_dict(self):
        return {
            "r": {"min": self.r_min, "max": self.r_max},
            "R": {"min": self.R_min, "max": self.R_max},
            "theta": {"min": self.theta_min, "max": self.theta_max},
        }

    @classmethod
    def from_dict(cls, data):
        return cls(
            r_min=float(data["r"]["min"]),
            r_max=float(data["r"]["max"]),
            R_min=float(data["R"]["min"]),
            R_max=float(data["R"]["max"]),
            theta_min=float(data["theta"]["min"]),
            theta_max=float(data["theta"]["max"]),
        )

    def save(self, path):
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(self.to_dict(), indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )

    @classmethod
    def load(cls, path):
        with Path(path).open("r", encoding="utf-8") as handle:
            return cls.from_dict(json.load(handle))


@dataclass
class NormalizedPoint:
    pid: str
    stage: str
    point_dir: Path
    coords: Coord
    nr: float
    nR: float
    ntheta: float

    def normalized(self):
        return (self.nr, self.nR, self.ntheta)


def build_points(items, normalization: Normalization):
    points = []
    for item in items:
        coords = item["coords"]
        nr, nR, ntheta = normalization.normalize(coords)
        points.append(
            NormalizedPoint(
                pid=str(item.get("pid", "")),
                stage=str(item.get("stage", "")),
                point_dir=Path(item.get("point_dir", ".")),
                coords=coords,
                nr=nr,
                nR=nR,
                ntheta=ntheta,
            )
        )
    return points


def write_table(csv_path, json_path, points, normalization: Normalization):
    csv_path = Path(csv_path)
    json_path = Path(json_path)
    csv_path.parent.mkdir(parents=True, exist_ok=True)
    json_path.parent.mkdir(parents=True, exist_ok=True)
    normalization.save(json_path)
    fieldnames = [
        "pid",
        "stage",
        "point_dir",
        "r",
        "R",
        "theta",
        "r_norm",
        "R_norm",
        "theta_norm",
    ]
    with csv_path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames)
        writer.writeheader()
        for point in points:
            writer.writerow(
                {
                    "pid": point.pid,
                    "stage": point.stage,
                    "point_dir": point.point_dir.as_posix(),
                    "r": f"{point.coords.r:.10f}",
                    "R": f"{point.coords.R:.10f}",
                    "theta": f"{point.coords.theta:.10f}",
                    "r_norm": f"{point.nr:.10f}",
                    "R_norm": f"{point.nR:.10f}",
                    "theta_norm": f"{point.ntheta:.10f}",
                }
            )
    return len(points)


def load_table(csv_path, json_path):
    normalization = Normalization.load(json_path)
    points = []
    with Path(csv_path).open("r", encoding="utf-8", newline="") as handle:
        for row in csv.DictReader(handle):
            coords = Coord(
                r=float(row["r"]),
                R=float(row["R"]),
                theta=float(row["theta"]),
            )
            points.append(
                NormalizedPoint(
                    pid=row.get("pid", ""),
                    stage=row.get("stage", ""),
                    point_dir=Path(row.get("point_dir", ".")),
                    coords=coords,
                    nr=row.get("r_norm"),
                    nR=row.get("R_norm"),
                    ntheta=row.get("theta_norm"),
                )
            )
    # Recompute normalized values to avoid stale/rounded table values.
    for point in points:
        point.nr, point.nR, point.ntheta = normalization.normalize(
            point.coords
        )
    return points, normalization


class NeighborIndex:
    def __init__(self, points, normalization=None, cell_size=0.05):
        self.points = list(points)
        self.normalization = normalization
        self.cell_size = float(cell_size)
        if self.cell_size <= 0:
            raise ValueError("cell_size must be positive")
        self.buckets = {}
        for point in self.points:
            self.buckets.setdefault(self._cell(point.normalized()), []).append(
                point
            )

    def _cell(self, normalized):
        return tuple(
            int(math.floor(value / self.cell_size))
            for value in normalized
        )

    def _distance(self, a, b):
        return math.sqrt(
            (a[0] - b[0]) ** 2
            + (a[1] - b[1]) ** 2
            + (a[2] - b[2]) ** 2
        )

    @staticmethod
    def _shell(base, radius):
        if radius == 0:
            yield base
            return
        bx, by, bz = base
        for dx in range(-radius, radius + 1):
            for dy in range(-radius, radius + 1):
                for dz in range(-radius, radius + 1):
                    if max(abs(dx), abs(dy), abs(dz)) != radius:
                        continue
                    yield (bx + dx, by + dy, bz + dz)

    def nearest(self, coord: Coord, k=3, predicate=None, exclude_dir=None):
        if self.normalization is None:
            raise ValueError("normalization is required for coordinate lookup")
        return self.nearest_normalized(
            self.normalization.normalize(coord),
            k=k,
            predicate=predicate,
            exclude_dir=exclude_dir,
        )

    def nearest_normalized(
        self,
        target,
        k=3,
        predicate=None,
        exclude_dir=None,
        exclude_pid=None,
    ):
        target = tuple(float(value) for value in target)
        base = self._cell(target)
        limit = max(1, int(k))
        max_radius = int(math.ceil(1.0 / self.cell_size)) + 2
        best = []
        seen = set()
        excluded = (
            Path(exclude_dir).resolve() if exclude_dir is not None else None
        )
        for radius in range(0, max_radius + 1):
            for cell in self._shell(base, radius):
                for point in self.buckets.get(cell, []):
                    if exclude_pid is not None and point.pid == exclude_pid:
                        continue
                    key = (point.pid, point.point_dir.as_posix())
                    if key in seen:
                        continue
                    seen.add(key)
                    if predicate is not None and not predicate(point):
                        continue
                    if excluded is not None:
                        try:
                            if point.point_dir.resolve() == excluded:
                                continue
                        except OSError:
                            pass
                    distance = self._distance(target, point.normalized())
                    best.append((distance, point))
            best.sort(key=lambda item: (item[0], item[1].pid))
            best = best[:limit]
            if best and len(best) >= limit:
                if best[-1][0] <= radius * self.cell_size:
                    break
        return best
