import os
import shutil
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
TEMPLATE = REPO / "src" / "simplan" / "templates" / "naca0012"


def su2_exe():
    return os.environ.get("SIMPLAN_SU2_CFD") or shutil.which("SU2_CFD")


needs_su2 = pytest.mark.skipif(su2_exe() is None, reason="SU2_CFD not found (set SIMPLAN_SU2_CFD)")


def make_su2_study(dest: Path, aoa, iters: int = 300, concurrency: int = 2, extra: str = "") -> Path:
    """A fast SU2 study on the 113x33 grid, capped at `iters` iterations."""
    dest.mkdir(parents=True, exist_ok=True)
    (dest / "case").mkdir(exist_ok=True)
    (dest / "grids").mkdir(exist_ok=True)
    cfg = (TEMPLATE / "case" / "case.cfg").read_text()
    cfg = cfg.replace("ITER= 3000", f"ITER= {iters}")
    (dest / "case" / "case.cfg").write_text(cfg)
    shutil.copy2(TEMPLATE / "grids" / "n0012_113-33.su2", dest / "grids")
    (dest / "study.yaml").write_text(f"""
name: test-sweep
template: case
solver: {{kind: su2, executable: {su2_exe()}, config: case.cfg, threads: 1}}
mesh: {{file: grids/n0012_113-33.su2}}
parameters:
  aoa: {list(aoa)}
outputs:
  - {{name: CL, column: CL}}
  - {{name: CD, column: CD}}
backend: {{kind: local, concurrency: {concurrency}}}
{extra}
""")
    return dest / "study.yaml"


FAKE_SOLVER = '''
import sys, time
x = float(sys.argv[1]); y = float(sys.argv[2]) if len(sys.argv) > 2 else 0.0
if x < 0:
    print("boom"); sys.exit(3)
time.sleep(float(sys.argv[3]) if len(sys.argv) > 3 else 0)
with open("history.csv", "w") as f:
    f.write('"Inner_Iter","f"\\n0, 1.0\\n1, %r\\n' % (x * x + y))
print("finished ok")
'''


def make_fake_study(dest: Path, xs, ys=None, design=None, sleep=0.0, concurrency=2) -> Path:
    """A study driven by a tiny Python 'solver' so the engine can be tested without SU2."""
    dest.mkdir(parents=True, exist_ok=True)
    (dest / "case").mkdir(exist_ok=True)
    (dest / "case" / "solver.py").write_text(FAKE_SOLVER)
    (dest / "case" / "notes.txt").write_text("x={{ x }}\n")
    params = f"  x: {xs}\n" + (f"  y: {ys}\n" if ys is not None else "")
    run = "python3 solver.py {{ x }}" + (" {{ y }}" if ys is not None else " 0") + f" {sleep}"
    (dest / "study.yaml").write_text(f"""
name: fake
template: case
solver: {{kind: command, run: "{run}", render: [notes.txt], success_text: "finished ok"}}
parameters:
{params}
{('design: ' + design) if design else ''}
outputs:
  - {{name: f, column: f}}
backend: {{kind: local, concurrency: {concurrency}}}
""")
    return dest / "study.yaml"
