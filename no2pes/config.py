from __future__ import annotations

from pathlib import Path

import yaml

_DEFAULTS = {
    "template": "template.in",
    "stage2": "config/stage2.csv",
    "stage2_bad_points": "config/stage2_bad_points.csv",
    "queue": "mpi",
    "pool_cores": 64,
    "tasks_per_64_cores": 6,
    "task_cores": 8,
    "job_queue": "serial",
    "job_cores": 8,
    "cores": 64,
    "runs_dir": "runs",
    "data_dir": "data",
    "state_dir": "state",
    "logs_dir": "logs",
    "theta_range": [0.0, 90.0],
    "min_bond": 0.6,
    "equilibrium": {"r": 2.2, "R": 0.5, "theta": 90.0},
    "donor_candidates": 3,
    "max_attempts": 2,
    "fresh_fallback": False,
    "poll": 15,
    "idle_poll": 10,
    "idle_timeout": 0,
    "stale_running_hours": 2,
    "cleanup_tmp": True,
    "archive_wfu": False,
    "archive_tmp": False,
    "molpro": {
        "command": "molpro",
        "args": [
            "-n",
            "{task_cores}",
            "-s",
            "-W",
            "./",
            "-d",
            "tmp/",
            "--no-xml-output",
        ],
    },
}


def relative_path(root, path):
    root = Path(root).resolve()
    target = Path(path).resolve()
    try:
        return target.relative_to(root).as_posix()
    except ValueError:
        return target.as_posix()


def load_yaml(path):
    path = Path(path)
    with path.open("r", encoding="utf-8") as handle:
        data = yaml.safe_load(handle)
    return {} if data is None else data


def project_root(script_file):
    return Path(script_file).resolve().parents[1]


def resolve_path(root, value):
    path = Path(value)
    if path.is_absolute():
        return path
    return (Path(root) / path).resolve()


def load_project(root, config_path=None):
    root = Path(root).resolve()
    path = Path(config_path) if config_path else root / "config" / "project.yaml"
    if not path.is_absolute():
        path = root / path
    data = load_yaml(path)
    if not isinstance(data, dict):
        raise ValueError(f"project config must be a mapping: {path}")

    merged = dict(_DEFAULTS)
    merged.update(data)
    for key, value in _DEFAULTS.items():
        if key not in merged:
            merged[key] = value
        elif isinstance(value, dict) and isinstance(merged[key], dict):
            for sub_key, sub_value in value.items():
                merged[key].setdefault(sub_key, sub_value)
    for key in ("template", "runs_dir", "data_dir", "state_dir", "logs_dir"):
        merged[key] = str(resolve_path(root, merged[key]))
    merged["stage2"] = str(
        resolve_path(root, merged.get("stage2", "config/stage2.csv"))
    )
    merged["stage2_bad_points"] = str(
        resolve_path(
            root,
            merged.get("stage2_bad_points", "config/stage2_bad_points.csv"),
        )
    )
    merged["_root"] = str(root)
    return merged


def load_stage(root, config_path):
    root = Path(root).resolve()
    path = Path(config_path)
    if not path.is_absolute():
        path = root / path
    return load_yaml(path)
