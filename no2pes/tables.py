from dataclasses import dataclass
from pathlib import Path


@dataclass
class TabResult:
    R: float
    energies: list
    numeric_rows: int
    n_states: int = 0


def _to_float(text):
    return float(text.replace("D", "E").replace("d", "e"))


def parse_table(path, n_states=None, expected_R=None):
    path = Path(path)
    if not path.exists():
        raise FileNotFoundError(str(path))
    rows = []
    with path.open("r", encoding="utf-8", errors="replace") as handle:
        for line in handle:
            fields = line.split()
            if len(fields) < 2:
                continue
            try:
                values = [_to_float(field) for field in fields]
            except ValueError:
                continue
            rows.append(values)
    if not rows:
        raise ValueError(f"no numeric rows in {path}")
    selected = rows
    if expected_R is not None:
        matching = [
            row for row in rows if abs(row[0] - float(expected_R)) <= 1e-3
        ]
        if matching:
            selected = matching
    if n_states is None:
        n_states = max(len(row) - 1 for row in selected)
    last = selected[-1]
    energies = list(last[1 : 1 + n_states])
    if len(energies) < n_states:
        energies.extend([float("nan")] * (n_states - len(energies)))
    return TabResult(
        R=last[0],
        energies=energies,
        numeric_rows=len(rows),
        n_states=n_states,
    )
