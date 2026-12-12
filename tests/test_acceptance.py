"""The five v0 acceptance tests. They run real SU2 cases (skipped if SU2_CFD is missing).

1. NACA 0012 sweep vs NASA TMR reference (slow; 225x65 + 449x129 grids): lift, and grid-extrapolated drag
2. Re-planning after apply shows zero changes, and re-applying runs nothing
3. Editing one parameter value re-runs only the case it affects
4. Killing apply mid-run and re-applying picks up where it stopped
5. The same study in two different folders gives identical fingerprints and results
"""

import csv
import json
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from simplan.planner import CREATE, RESUME, UNCHANGED, make_plan
from simplan.runner import apply
from simplan.state import State
from simplan.study import load_study
from conftest import REPO, make_su2_study, needs_su2

pytestmark = [needs_su2, pytest.mark.su2]


def run(p):
    return apply(load_study(p), assume_yes=True, out=lambda *_: None)


def plan(p):
    s = load_study(p)
    return make_plan(s, State(s.state_dir))


def state(p):
    return json.loads((Path(p).parent / ".simplan" / "state.json").read_text())


def results(p):
    return list(csv.DictReader(open(Path(p).parent / "results.csv")))


TMR = REPO / "examples" / "naca0012_tmr"


@pytest.fixture(scope="module")
def tmr():
    """Run the TMR validation study in the example folder. simplan caches finished cases,
    so after the first (~30 min) run this is instant unless an input changed."""
    if not all((TMR / "grids" / g).exists() for g in ("n0012_225-65.su2", "n0012_449-129.su2")):
        assert subprocess.call([sys.executable, str(TMR / "fetch_grid.py")]) == 0
    assert apply(load_study(TMR / "study.yaml"), assume_yes=True, out=lambda *_: None) == 0
    sys.path.insert(0, str(TMR))
    import compare
    return {(r[0], r[1]): r for r in compare.compare(TMR / "results.csv")}


@pytest.mark.slow
@pytest.mark.parametrize("aoa", [0, 10, 15])
def test_1a_lift_matches_nasa_tmr(tmr, aoa):
    a, q, value, ref, err, ok, note = tmr[(aoa, "CL")]
    assert ok, f"CL={value} vs CFL3D {ref} ({note})"


@pytest.mark.slow
@pytest.mark.parametrize("aoa", [0, 10, pytest.param(15, marks=pytest.mark.xfail(strict=True, reason=(
    "Known gap: at 15 deg the 225x65 grid is outside the asymptotic range (drag error shrinks ~5x per "
    "grid doubling, not 4x), so second-order extrapolation overshoots to ~-6%. Needs the 897x257 grid. "
    "See VALIDATION.md.")))])
def test_1b_extrapolated_drag_matches_nasa_tmr(tmr, aoa):
    a, q, value, ref, err, ok, note = tmr[(aoa, "CD_ext")]
    assert ok, f"extrapolated CD={value:.5f} vs CFL3D {ref} ({err:+.1%}; {note})"


def test_2_replan_is_a_noop(tmp_path):
    p = make_su2_study(tmp_path, [0, 4, 8])
    assert run(p) == 0
    before = state(p)
    assert [c.action for c in plan(p).cases] == [UNCHANGED] * 3
    assert run(p) == 0
    after = state(p)
    for cid, rec in after["cases"].items():
        assert rec["attempts"] == 1 and rec["finished"] == before["cases"][cid]["finished"]


def test_3_editing_one_parameter_reruns_only_that_case(tmp_path):
    p = make_su2_study(tmp_path, [0, 4, 8])
    run(p)
    p.write_text(p.read_text().replace("aoa: [0, 4, 8]", "aoa: [0, 4, 9]"))
    acts = {c.params["aoa"]: c.action for c in plan(p).cases}
    assert acts == {0: UNCHANGED, 4: UNCHANGED, 9: CREATE}
    t0 = time.time()
    assert run(p) == 0
    st = state(p)
    ran = [r for r in st["cases"].values() if r.get("started", "") and r["params"]["aoa"] == 9]
    assert len(ran) == 1
    assert sum(r["attempts"] for r in st["cases"].values()) == 4  # 3 originals + 1 new, nothing repeated
    assert {float(r["aoa"]) for r in results(p)} == {0, 4, 9}


@pytest.mark.skipif(sys.platform == "win32", reason="uses POSIX process groups")
def test_4_kill_and_resume(tmp_path):
    p = make_su2_study(tmp_path, [0, 2, 4, 6, 8, 10], iters=600, concurrency=1)
    env = dict(os.environ, PYTHONPATH=str(REPO / "src"))
    proc = subprocess.Popen([sys.executable, "-m", "simplan", "apply", "--yes", "-f", str(p)],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            env=env, start_new_session=True)
    sp = tmp_path / ".simplan" / "state.json"
    deadline = time.time() + 120
    while time.time() < deadline:
        try:
            st = json.loads(sp.read_text())
            ok = sum(r["status"] == "succeeded" for r in st["cases"].values())
            running = sum(r["status"] == "running" for r in st["cases"].values())
            if ok >= 2 and running == 1:
                break
        except (OSError, ValueError, KeyError):
            pass
        time.sleep(0.2)
    else:
        pytest.fail("apply never got two cases done")
    os.killpg(proc.pid, signal.SIGKILL)  # hard crash: no cleanup runs
    proc.wait()
    done_before = {cid for cid, r in state(p)["cases"].items() if r["status"] == "succeeded"}
    assert (tmp_path / ".simplan" / "apply.lock").exists()        # stale lock left behind
    acts = [c.action for c in plan(p).cases]
    assert acts.count(UNCHANGED) == len(done_before) and acts.count(RESUME) == 1

    assert run(p) == 0                                            # takes over the stale lock
    st = state(p)
    assert all(r["status"] == "succeeded" for r in st["cases"].values())
    for cid in done_before:
        assert st["cases"][cid]["attempts"] == 1                 # finished cases were not redone
    assert len(results(p)) == 6 and all(r["status"] == "succeeded" for r in results(p))


def test_5_same_study_two_folders_identical(tmp_path):
    a = make_su2_study(tmp_path / "laptop" / "a", [0, 6])
    b = make_su2_study(tmp_path / "elsewhere" / "deeper" / "b", [0, 6])
    assert run(a) == 0 and run(b) == 0
    ra, rb = results(a), results(b)
    assert [r["case_id"] for r in ra] == [r["case_id"] for r in rb]
    for x, y in zip(ra, rb):
        assert x["CL"] == y["CL"] and x["CD"] == y["CD"]           # bit-identical at threads=1
