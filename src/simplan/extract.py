"""Pull scalar outputs out of a finished case."""

from __future__ import annotations

import csv
import re
from pathlib import Path


def _clean(h: str) -> str:
    return h.strip().strip('"').strip()


def read_history(path: Path) -> tuple:
    with open(path, newline="") as f:
        rows = list(csv.reader(f))
    if not rows:
        return [], []
    header = [_clean(h) for h in rows[0]]
    data = []
    for r in rows[1:]:
        if not r or all(not c.strip() for c in r):
            continue
        try:
            data.append([float(c) for c in r])
        except ValueError:
            continue
    return header, data


def extract(outputs: list, case_dir: Path, history_name: str, log_name: str) -> tuple:
    """Return ({name: value or None}, [error messages])."""
    values, errors = {}, []
    hist = None
    for o in outputs:
        name = o["name"]
        values[name] = None
        try:
            if o["from"] == "history":
                if hist is None:
                    hp = case_dir / history_name
                    if not hp.exists():
                        raise ValueError(f"no {history_name} written")
                    hist = read_history(hp)
                header, data = hist
                col = o["column"]
                if col not in header:
                    lower = [h.lower() for h in header]
                    if col.lower() not in lower:
                        raise ValueError(f"column '{col}' not in {history_name} "
                                         f"(columns: {', '.join(header)})")
                    idx = lower.index(col.lower())
                else:
                    idx = header.index(col)
                series = [row[idx] for row in data if len(row) > idx]
                if not series:
                    raise ValueError(f"{history_name} has no data rows")
                if o["at"] in ("drift", "band"):
                    # solver-agnostic "has this quantity stopped moving?" measures over the
                    # last `window` iterations, relative to the quantity's size.
                    #   drift: |end - value `window` iterations earlier|  (two points)
                    #   band:  max - min over the whole window, so an oscillation that
                    #          happens to return to the same value is still caught
                    # `floor` keeps a quantity that is near zero (lift at 0 deg) from
                    # dividing by ~0: the change is divided by max(|scale|, floor).
                    w = o.get("window", 200)
                    if len(series) < w + 1:
                        # never shrink the window: comparing against the first iterations
                        # (the initial guess) gives a meaningless number
                        raise ValueError(f"{o['at']} window is {w} iterations but {history_name} has only "
                                         f"{len(series)} rows; lower the window or run more iterations")
                    tail = series[-1 - w:]
                    if o["at"] == "drift":
                        change, scale = abs(tail[-1] - tail[0]), abs(tail[-1])
                    else:
                        change, scale = max(tail) - min(tail), abs(sum(tail) / len(tail))
                    values[name] = change / max(scale, float(o.get("floor", 0.0)), 1e-30)
                else:
                    values[name] = {"last": series[-1], "max": max(series), "min": min(series)}[o["at"]]
            else:
                text = (case_dir / log_name).read_text(errors="replace")
                matches = list(re.finditer(o["regex"], text, re.M))
                if not matches:
                    raise ValueError(f"regex {o['regex']!r} found nothing in {log_name}")
                m = matches[-1]
                values[name] = float(m.group(1) if m.groups() else m.group(0))
        except (OSError, ValueError, IndexError) as e:
            errors.append(f"output '{name}': {e}")
    return values, errors


def run_checks(checks: list, values: dict) -> list:
    failed = []
    for c in checks:
        v = values.get(c["output"])
        if v is None:
            failed.append(f"{c['output']} missing")
            continue
        if "min" in c and v < c["min"]:
            failed.append(f"{c['output']}={v:.6g} < min {c['min']}")
        if "max" in c and v > c["max"]:
            failed.append(f"{c['output']}={v:.6g} > max {c['max']}")
    return failed
