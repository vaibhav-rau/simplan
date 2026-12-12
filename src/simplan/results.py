"""The results table: one row per case in the current study."""

from __future__ import annotations

import csv
import io
import json
from pathlib import Path

from simplan.state import atomic_write


def rows_for(study, state, points_with_ids) -> tuple:
    pnames = list(study.parameters)
    onames = [o["name"] for o in study.outputs]
    cols = ["case_id"] + pnames + onames + ["status", "runtime_s", "error"]
    rows = []
    for case_id, params in points_with_ids:
        rec = state.cases.get(case_id, {}) if case_id else {}
        outs = rec.get("outputs") or {}
        row = {"case_id": case_id or "", **params}
        for o in onames:
            row[o] = outs.get(o)
        row["status"] = rec.get("status", "pending")
        rt = rec.get("runtime_s")
        row["runtime_s"] = round(rt, 2) if rt is not None else None
        row["error"] = rec.get("error", "")
        rows.append(row)
    return cols, rows


def to_csv(cols, rows) -> str:
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=cols, lineterminator="\n")
    w.writeheader()
    for r in rows:
        w.writerow({k: ("" if r.get(k) is None else r.get(k)) for k in cols})
    return buf.getvalue()


def write_results(study, state, plan) -> list:
    """Write results.csv (always) and results.parquet (if pandas + pyarrow are installed)."""
    cols, rows = rows_for(study, state, [(c.case_id, c.params) for c in plan.cases])
    written = []
    path = study.root / "results.csv"
    atomic_write(path, to_csv(cols, rows))
    written.append(path)
    try:
        import pandas as pd  # optional
        pq = study.root / "results.parquet"
        pd.DataFrame(rows, columns=cols).to_parquet(pq, index=False)
        written.append(pq)
    except Exception:
        pass
    return written


def table(cols, rows, max_width: int = 14) -> str:
    def cell(v):
        if v is None:
            return "-"
        if isinstance(v, float):
            return f"{v:.6g}"
        s = str(v)
        return s if len(s) <= max_width else s[: max_width - 1] + "…"
    grid = [[cell(r.get(c)) for c in cols] for r in rows]
    widths = [max(len(c), *(len(g[i]) for g in grid)) if grid else len(c) for i, c in enumerate(cols)]
    lines = ["  ".join(c.ljust(w) for c, w in zip(cols, widths)),
             "  ".join("-" * w for w in widths)]
    lines += ["  ".join(v.ljust(w) for v, w in zip(g, widths)) for g in grid]
    return "\n".join(lines)


def to_json(cols, rows) -> str:
    return json.dumps(rows, indent=1)
