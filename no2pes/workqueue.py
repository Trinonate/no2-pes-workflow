from __future__ import annotations

import fcntl
import hashlib
import os
import re
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from .task import read_json, write_json_atomic


_SHARDS = [f"{index:02x}" for index in range(16)]


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _queue_dir(state_dir: Path) -> Path:
    return Path(state_dir) / "queue"


def _safe_component(value: str) -> str:
    text = re.sub(r"[^A-Za-z0-9._-]+", "_", str(value)).strip("._")
    return text or "unknown"


def _shard_for_pid(pid: str) -> str:
    digest = hashlib.sha1(str(pid).encode("utf-8")).hexdigest()
    return f"{int(digest[:2], 16) % 16:02x}"


def ensure_queue(state_dir: Path) -> None:
    queue = _queue_dir(state_dir)
    for shard in _SHARDS:
        (queue / "ready" / shard).mkdir(parents=True, exist_ok=True)
    for name in ("running", "done", "failed"):
        (queue / name).mkdir(parents=True, exist_ok=True)


def task_filename(pid: str) -> str:
    return f"{_safe_component(pid)}.task.json"


def enqueue(state_dir: Path, task_data: dict) -> Path:
    ensure_queue(state_dir)
    data = dict(task_data)
    pid = data.get("pid")
    if not pid:
        raise ValueError("task data has no pid")
    data.setdefault("enqueued_utc", _utc_now())
    shard = _shard_for_pid(pid)
    path = _queue_dir(state_dir) / "ready" / shard / task_filename(pid)
    write_json_atomic(path, data)
    return path


def claim(
    state_dir: Path, pool_id: str, worker_id: str
) -> tuple[Path, dict] | None:
    ensure_queue(state_dir)
    queue = _queue_dir(state_dir)
    lock_path = queue / "claim.lock"
    running_dir = (
        queue
        / "running"
        / _safe_component(pool_id)
        / _safe_component(worker_id)
    )
    running_dir.mkdir(parents=True, exist_ok=True)

    with lock_path.open("a+", encoding="utf-8") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        try:
            for shard in _SHARDS:
                shard_dir = queue / "ready" / shard
                for source in sorted(shard_dir.glob("*.task.json")):
                    destination = running_dir / source.name
                    try:
                        os.replace(str(source), str(destination))
                    except OSError:
                        continue
                    data = read_json(destination)
                    return destination, data
            return None
        finally:
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)


def finish(state_dir: Path, claimed_path: Path, target: str) -> Path:
    if target not in ("done", "failed"):
        raise ValueError("target must be 'done' or 'failed'")
    queue = _queue_dir(state_dir)
    destination_dir = queue / target
    destination_dir.mkdir(parents=True, exist_ok=True)
    claimed_path = Path(claimed_path)
    if not claimed_path.exists():
        raise FileNotFoundError(str(claimed_path))
    destination = destination_dir / claimed_path.name
    os.replace(str(claimed_path), str(destination))
    return destination


def _move_to_ready(state_dir: Path, source: Path, pid: str | None) -> None:
    queue = _queue_dir(state_dir)
    if not pid:
        pid = source.name[: -len(".task.json")] if source.name.endswith(
            ".task.json"
        ) else source.stem
    shard = _shard_for_pid(pid)
    destination_dir = queue / "ready" / shard
    destination_dir.mkdir(parents=True, exist_ok=True)
    os.replace(str(source), str(destination_dir / source.name))


def recover_running(state_dir: Path) -> int:
    ensure_queue(state_dir)
    running = _queue_dir(state_dir) / "running"
    count = 0
    for source in sorted(running.glob("*/*/*.task.json")):
        try:
            data = read_json(source)
        except Exception:
            data = {}
        _move_to_ready(state_dir, source, data.get("pid"))
        count += 1
    return count


def recover_stale_running(state_dir: Path, stale_seconds: float) -> int:
    ensure_queue(state_dir)
    running = _queue_dir(state_dir) / "running"
    now = datetime.now(timezone.utc).timestamp()
    count = 0
    for source in sorted(running.glob("*/*/*.task.json")):
        try:
            age = now - source.stat().st_mtime
        except OSError:
            continue
        if age <= float(stale_seconds):
            continue
        try:
            data = read_json(source)
        except Exception:
            data = {}
        _move_to_ready(state_dir, source, data.get("pid"))
        count += 1
    return count


def count_ready(state_dir: Path) -> int:
    ready = _queue_dir(state_dir) / "ready"
    if not ready.exists():
        return 0
    return sum(1 for _ in ready.glob("*/*.task.json"))


def stop_requested(state_dir: Path) -> bool:
    return (Path(state_dir) / "stop.flag").exists()


def request_stop(state_dir: Path) -> None:
    path = Path(state_dir) / "stop.flag"
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=".stop.flag.", suffix=".tmp", dir=str(path.parent)
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(_utc_now() + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def clear_stop(state_dir: Path) -> None:
    try:
        (Path(state_dir) / "stop.flag").unlink()
    except FileNotFoundError:
        pass
