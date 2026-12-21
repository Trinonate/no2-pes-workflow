from __future__ import annotations

import re
import shlex
import subprocess
from dataclasses import dataclass
from pathlib import Path

ALIVE_STATES = {"PEND", "RUN", "PSUSP", "USUSP", "SSUSP", "WAIT"}
ENDED_STATES = {"DONE", "EXIT", "UNKWN", "ZOMBI"}


@dataclass(frozen=True)
class ResourcePlan:
    cores: int
    pool_cores: int
    pools: int
    workers_per_pool: int
    task_cores: int

    @property
    def concurrent_tasks(self) -> int:
        return self.pools * self.workers_per_pool


def plan_resources(project: dict, cores: int | None = None) -> ResourcePlan:
    pool_cores = int(project.get("pool_cores", 64))
    task_cores = int(project.get("task_cores", 8))
    tasks_per_64 = int(project.get("tasks_per_64_cores", 6))
    if pool_cores <= 0:
        raise ValueError("pool_cores must be positive")
    if task_cores <= 0:
        raise ValueError("task_cores must be positive")
    if tasks_per_64 <= 0:
        raise ValueError("tasks_per_64_cores must be positive")

    if cores is None:
        cores = int(project.get("cores", pool_cores))
    cores = int(cores)
    if cores <= 0:
        raise ValueError("cores must be positive")
    if cores % pool_cores != 0:
        raise ValueError(
            f"cores={cores} must be a multiple of pool_cores={pool_cores}"
        )
    pools = cores // pool_cores
    workers_per_pool = max(1, int(round(tasks_per_64 * pool_cores / 64)))
    return ResourcePlan(
        cores=cores,
        pool_cores=pool_cores,
        pools=pools,
        workers_per_pool=workers_per_pool,
        task_cores=task_cores,
    )


def _safe_name(value: str) -> str:
    text = re.sub(r"[^A-Za-z0-9_]+", "_", str(value)).strip("_")
    return text or "no2"


def pool_job_script(
    project: dict,
    plan: ResourcePlan,
    pool_id: str,
    project_root: Path | str,
) -> str:
    root = shlex.quote(str(Path(project_root).resolve()))
    pool = shlex.quote(str(pool_id))
    queue = shlex.quote(str(project.get("queue", "mpi")))
    job_name = _safe_name(f"no2_{pool_id}")
    return f"""#!/bin/bash
#BSUB -J {job_name}
#BSUB -q {queue}
#BSUB -n {plan.pool_cores}
#BSUB -o pool_%J.out
#BSUB -e pool_%J.err

set -u
cd {root}
for i in $(seq 1 {plan.workers_per_pool}); do
    python3 -m no2pes.worker \\
        --project-root {root} \\
        --pool-id {pool} \\
        --worker-id "$i" \\
        --task-cores {plan.task_cores} &
done
wait
"""


def write_pool_files(
    project: dict,
    plan: ResourcePlan,
    pool_id: str,
    pool_dir: Path,
    project_root: Path | str,
) -> Path:
    pool_dir = Path(pool_dir)
    pool_dir.mkdir(parents=True, exist_ok=True)
    script = pool_job_script(project, plan, pool_id, project_root)
    job_path = pool_dir / "job.sh"
    job_path.write_text(script, encoding="utf-8")
    job_path.chmod(0o755)
    return job_path


def submit_pool(pool_dir: Path) -> str:
    pool_dir = Path(pool_dir)
    job_path = pool_dir / "job.sh"
    if not job_path.exists():
        raise FileNotFoundError(str(job_path))
    with job_path.open("r", encoding="utf-8") as stdin:
        result = subprocess.run(
            ["bsub"],
            cwd=str(pool_dir),
            stdin=stdin,
            capture_output=True,
            text=True,
        )
    output = (result.stdout or "") + (result.stderr or "")
    if result.returncode != 0:
        raise RuntimeError(f"bsub failed: {output.strip()}")
    match = re.search(r"Job <(\d+)>", output)
    if not match:
        raise RuntimeError(f"cannot parse bsub job id: {output.strip()}")
    return match.group(1)


def submit_task(task_dir: Path) -> str:
    task_dir = Path(task_dir)
    job_path = task_dir / "job.sh"
    if not job_path.exists():
        raise FileNotFoundError(str(job_path))
    with job_path.open("r", encoding="utf-8") as stdin:
        result = subprocess.run(
            ["bsub"],
            cwd=str(task_dir),
            stdin=stdin,
            capture_output=True,
            text=True,
        )
    output = (result.stdout or "") + (result.stderr or "")
    if result.returncode != 0:
        raise RuntimeError(f"bsub failed: {output.strip()}")
    match = re.search(r"Job <(\d+)>", output)
    if not match:
        raise RuntimeError(f"cannot parse bsub job id: {output.strip()}")
    return match.group(1)


def job_stat(jobid: str | None) -> str:
    if not jobid:
        return ""
    try:
        result = subprocess.run(
            ["bjobs", "-noheader", str(jobid)],
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return "UNKNOWN"
    if result.returncode != 0:
        text = (result.stdout or "") + (result.stderr or "")
        if "not found" in text.lower():
            return ""
        return "UNKNOWN"
    text = (result.stdout or "") + (result.stderr or "")
    if "not found" in text.lower():
        return ""
    for line in result.stdout.splitlines():
        fields = line.split()
        if not fields or not fields[0].isdigit():
            continue
        if len(fields) >= 3:
            return fields[2]
    return "UNKNOWN"


def job_alive(jobid: str | None) -> bool:
    return job_stat(jobid) in ALIVE_STATES


def kill_job(jobid: str | None) -> bool:
    if not jobid:
        return False
    try:
        result = subprocess.run(
            ["bkill", str(jobid)],
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return False
    return result.returncode == 0
