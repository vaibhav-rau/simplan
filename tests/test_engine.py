"""Plan/apply/state logic, driven by a fake solver (no SU2 needed)."""

import sys

import pytest
import json

from simplan.planner import CREATE, RERUN, RETRY, UNCHANGED, make_plan
from simplan.runner import apply
from simplan.state import State
from simplan.study import load_study
from conftest import make_fake_study


def _apply(p):
    s = load_study(p)
    return apply(s, assume_yes=True, out=lambda *_: None)


def _plan(p):
    s = load_study(p)
    return make_plan(s, State(s.state_dir))


def test_apply_then_noop(tmp_path):
    p = make_fake_study(tmp_path, [1, 2, 3])
    assert _apply(p) == 0
    plan = _plan(p)
    assert [c.action for c in plan.cases] == [UNCHANGED] * 3
    rows = (tmp_path / "results.csv").read_text().splitlines()
    assert rows[0].startswith("case_id,x,f,status") and len(rows) == 4
    assert "4" in rows[2]  # f = x^2 for x=2


def test_new_value_creates_only_that_case(tmp_path):
    p = make_fake_study(tmp_path, [1, 2, 3])
    _apply(p)
    p.write_text(p.read_text().replace("x: [1, 2, 3]", "x: [1, 2, 4]"))
    acts = {c.params["x"]: c.action for c in _plan(p).cases}
    assert acts == {1: UNCHANGED, 2: UNCHANGED, 4: CREATE}
    assert len(_plan(p).orphans) == 1


def test_template_edit_reruns_with_reason(tmp_path):
    p = make_fake_study(tmp_path, [1, 2])
    _apply(p)
    (tmp_path / "case" / "notes.txt").write_text("x={{ x }} edited\n")
    plan = _plan(p)
    assert {c.action for c in plan.cases} == {RERUN}
    assert "notes.txt changed" in plan.cases[0].reason


def test_failed_case_is_retried(tmp_path):
    p = make_fake_study(tmp_path, [-1, 2])
    assert _apply(p) == 1
    st = json.loads((tmp_path / ".simplan" / "state.json").read_text())
    assert sorted(r["status"] for r in st["cases"].values()) == ["failed", "succeeded"]
    acts = {c.params["x"]: c.action for c in _plan(p).cases}
    assert acts[-1] == RETRY and acts[2] == UNCHANGED


def test_state_is_versioned(tmp_path):
    p = make_fake_study(tmp_path, [1, 2])
    _apply(p)
    hist = sorted((tmp_path / ".simplan" / "history").glob("state-*.json"))
    assert len(hist) == 2  # before-apply and after-apply snapshots
    st = json.loads((tmp_path / ".simplan" / "state.json").read_text())
    assert st["serial"] >= 5 and st["format"] == 1 and st["lineage"]


def test_finished_case_recovered_from_disk(tmp_path):
    """A case that finished but whose state write was lost is adopted, not rerun."""
    p = make_fake_study(tmp_path, [1, 2])
    _apply(p)
    sp = tmp_path / ".simplan" / "state.json"
    st = json.loads(sp.read_text())
    for r in st["cases"].values():
        r["status"] = "running"
    sp.write_text(json.dumps(st))
    plan = _plan(p)
    assert {c.action for c in plan.cases} == {UNCHANGED}
    assert all(c.recovered for c in plan.cases)


def test_mesh_file_placeholder_and_mesh_command(tmp_path):
    import sys
    p = make_fake_study(tmp_path, [1, 2], ys=[3, 4])
    (tmp_path / "grids").mkdir()
    for g in "34":
        (tmp_path / "grids" / f"m_{g}.txt").write_text(g)
    p.write_text(p.read_text() + '\nmesh: {file: "grids/m_{{ y }}.txt"}\n')
    plan = _plan(p)
    assert len({c.components["mesh"]["sha256"] for c in plan.cases}) == 2
    assert not plan.warnings
    # a generated mesh: built once per distinct recipe, shared by the cases that use it
    q = make_fake_study(tmp_path / "gen", [1, 2], ys=[3, 4])
    (tmp_path / "gen" / "mk.py").write_text("import sys; open('mesh.txt','w').write(sys.argv[1])")
    q.write_text(q.read_text() + f'\nmesh: {{command: "{sys.executable} mk.py {{{{ y }}}}", inputs: [mk.py], output: mesh.txt, parameters: [y]}}\n')
    assert _apply(q) == 0
    assert len(list((tmp_path / "gen" / ".simplan" / "meshes").iterdir())) == 2
    assert (tmp_path / "gen" / "runs").exists()


@pytest.mark.skipif(sys.platform == "win32", reason="sends SIGINT to a process group (POSIX)")
def test_ctrl_c_in_a_terminal_marks_cases_interrupted_and_leaves_no_solver(tmp_path):
    """A real terminal's Ctrl-C hits simplan AND its solvers at once (found on Windows, where it
    produced 'failed' cases and an orphaned SU2). Send SIGINT to the whole process group."""
    import json, os, signal, subprocess, time
    from conftest import REPO
    p = make_fake_study(tmp_path, [1, 2, 3, 4], sleep=20.0, concurrency=2)
    env = dict(os.environ, PYTHONPATH=str(REPO / "src"))
    proc = subprocess.Popen([sys.executable, "-m", "simplan", "apply", "--yes", "-f", str(p)],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=env,
                            start_new_session=True)
    state_file = tmp_path / ".simplan" / "state.json"
    def running():
        try:
            return [k for k, r in json.loads(state_file.read_text())["cases"].items() if r["status"] == "running"]
        except (OSError, ValueError):
            return []
    end = time.time() + 30
    while len(running()) < 2 and time.time() < end:
        time.sleep(0.1)
    assert len(running()) == 2
    os.killpg(proc.pid, signal.SIGINT)                     # like pressing Ctrl-C in the terminal
    assert proc.wait(30) == 130
    st = json.loads(state_file.read_text())["cases"]
    statuses = sorted(r["status"] for r in st.values())
    assert "failed" not in statuses and statuses.count("interrupted") >= 2, statuses
    time.sleep(0.5)
    left = subprocess.run(["pgrep", "-f", str(tmp_path)], capture_output=True, text=True).stdout.split()
    assert left == [], f"solver processes left running: {left}"
    s = load_study(p)
    acts = {c.action for c in make_plan(s, State(s.state_dir)).cases}
    assert "retry" not in acts and "resume" in acts


@pytest.mark.parametrize("code", [130, 0xC000013A])
def test_solver_killed_by_ctrl_c_is_interrupted_not_failed(tmp_path, code):
    """Deterministic version of the race above: the solver exits with a Ctrl-C exit code before
    simplan's main thread has seen the interrupt. It must be 'interrupted' (resume), not 'failed'."""
    p = make_fake_study(tmp_path, [1])
    exit_cmd = f"exit {code}" if code < 256 else f'{sys.executable} -c "import sys; sys.exit({code})"'
    p.write_text(p.read_text().replace('run: "python3 solver.py {{ x }} 0 0.0"', f"run: '{exit_cmd}'"))
    if code >= 256 and sys.platform != "win32":
        pytest.skip("exit codes above 255 only exist on Windows")
    apply(load_study(p), assume_yes=True, out=lambda *_: None)
    s = load_study(p)
    st = State(s.state_dir)
    assert [r["status"] for r in st.cases.values()] == ["interrupted"]
    assert [c.action for c in make_plan(s, st).cases] == ["resume"]


def test_drift_window_longer_than_history_is_an_error_not_a_number(tmp_path):
    """Found on the real-SLURM run: 400 iterations with window 500 reported drift=155 (vs iteration 0)."""
    from simplan.extract import extract
    d = tmp_path / "case"; d.mkdir()
    (d / "history.csv").write_text("Inner_Iter,CD\n" + "".join(f"{i},{0.01 + 1.0 / (i + 1)}\n" for i in range(400)))
    outs = [{"name": "CD_drift", "from": "history", "column": "CD", "at": "drift", "window": 500}]
    values, errs = extract(outs, d, "history.csv", "solver.log")
    assert values["CD_drift"] is None and errs and "only 400 rows" in errs[0]
    outs[0]["window"] = 100
    values, errs = extract(outs, d, "history.csv", "solver.log")
    cd = lambda i: 0.01 + 1.0 / (i + 1)
    assert not errs and abs(values["CD_drift"] - abs(cd(399) - cd(299)) / cd(399)) < 1e-12


def test_local_concurrency_fits_the_cores():
    """2 cases x 2 threads on a 2-core machine would make each case run ~2x slower and time out."""
    from simplan.runner import fit_to_cores
    assert fit_to_cores(2, 2, "local", cpus=2)[0] == 1
    assert "needs 4 cores" in fit_to_cores(2, 2, "local", cpus=2)[1]
    assert fit_to_cores(2, 2, "local", cpus=8) == (2, "")
    assert fit_to_cores(4, 8, "local", cpus=4)[0] == 1      # threads alone exceed the cores: one at a time
    assert fit_to_cores(4, 1, "slurm", cpus=1) == (4, "")    # SLURM gives each job its own cores
