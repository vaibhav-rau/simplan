"""SLURM backend, tested against a fake SLURM (tests/fake_slurm/fakeslurm.py).

The fake runs real job scripts through real `sbatch`/`squeue`/`sacct`/`scancel` command
names on PATH, enforces #SBATCH --time, and keeps jobs alive after the submitting process
dies, like a cluster. It is NOT real SLURM: see README "Running on a SLURM cluster".
"""

import csv
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from simplan.planner import CREATE, RESUME, RETRY, UNCHANGED, make_plan
from simplan.runner import apply
from simplan.state import State
from simplan.study import StudyError, load_study
from conftest import REPO, make_fake_study, make_su2_study, needs_su2

FAKE = Path(__file__).resolve().parent / "fake_slurm" / "fakeslurm.py"
pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="fake SLURM needs POSIX")

SLURM_BACKEND = """backend:
  kind: slurm
  concurrency: {conc}
  partition: cpu-small
  account: gts-test
  qos: inferno
  cpus_per_task: 1
  time_limit: "{time}"
  modules: [gcc/12.3.0, su2/8.6.0]
  poll_seconds: 0.2
  lost_after_seconds: 20
"""


class Fake:
    def __init__(self, spool):
        self.spool = spool

    def submissions(self):
        p = self.spool / "sbatch.log"
        return p.read_text().splitlines() if p.exists() else []

    def jobs(self):
        return {p.stem: json.loads(p.read_text()) for p in (self.spool / "jobs").glob("*.json")}

    def max_running(self):
        return int((self.spool / "max_running").read_text())

    def fail(self, jid):
        subprocess.run([sys.executable, str(FAKE), "fail", str(jid)], check=True)


@pytest.fixture
def fake_slurm(tmp_path, monkeypatch):
    spool, bindir = tmp_path / "slurm_spool", tmp_path / "slurm_bin"
    bindir.mkdir()
    for cmd in ("sbatch", "squeue", "sacct", "scancel"):
        shim = bindir / cmd
        shim.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{FAKE}" {cmd} "$@"\n')
        shim.chmod(0o755)
    module = bindir / "module"                   # the mock cluster's module system: logs what is loaded
    module.write_text(f'#!/bin/sh\necho "$@" >> "{spool}/module.log"\n')
    module.chmod(0o755)
    monkeypatch.setenv("FAKE_SLURM_DIR", str(spool))
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")
    fake = Fake(spool)
    yield fake
    for jid, job in fake.jobs().items():          # leave nothing running
        if job["state"] in ("PENDING", "RUNNING"):
            subprocess.run([sys.executable, str(FAKE), "scancel", jid])


def to_slurm(study_yaml: Path, conc=2, time_limit="00:01:00") -> Path:
    text = re.sub(r"^backend: \{kind: local, concurrency: \d+\}\s*$",
                  SLURM_BACKEND.format(conc=conc, time=time_limit), study_yaml.read_text(), flags=re.M)
    study_yaml.write_text(text)
    return study_yaml


def slurm_study(dest, xs, sleep=0.0, conc=2, time_limit="00:01:00"):
    return to_slurm(make_fake_study(dest, xs, sleep=sleep, concurrency=conc), conc, time_limit)


def run(p):
    return apply(load_study(p), assume_yes=True, out=lambda *_: None)


def plan(p):
    s = load_study(p)
    return make_plan(s, State(s.state_dir))


def state(p):
    return json.loads((Path(p).parent / ".simplan" / "state.json").read_text())


def results(p):
    return list(csv.DictReader(open(Path(p).parent / "results.csv")))


def wait_until(pred, timeout=60, step=0.1):
    end = time.time() + timeout
    while time.time() < end:
        try:
            if pred():
                return True
        except (OSError, ValueError, KeyError):
            pass
        time.sleep(step)
    raise AssertionError("condition not reached in time")


def spawn_apply(p):
    env = dict(os.environ, PYTHONPATH=str(REPO / "src"))
    return subprocess.Popen([sys.executable, "-m", "simplan", "apply", "--yes", "-f", str(p)],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=env,
                            start_new_session=True)


def running_jobs(p):
    return [r for r in state(p)["cases"].values() if r["status"] == "running" and r.get("job_id")]


# ---------------------------------------------------------------------------------------

def test_slurm_matches_local_and_writes_a_proper_job_script(tmp_path, fake_slurm):
    local = make_fake_study(tmp_path / "local", [1, 2, 3])
    slurm = slurm_study(tmp_path / "slurm", [1, 2, 3])
    assert run(local) == 0 and run(slurm) == 0
    rl, rs = results(local), results(slurm)
    assert [(r["case_id"], r["f"]) for r in rl] == [(r["case_id"], r["f"]) for r in rs]
    assert len(fake_slurm.submissions()) == 3
    script = (tmp_path / "slurm" / "runs" / rs[0]["case_id"] / "simplan_job.sh").read_text()
    for line in ("#SBATCH --partition=cpu-small", "#SBATCH --account=gts-test", "#SBATCH --qos=inferno",
                 "#SBATCH --time=00:01:00", "#SBATCH --cpus-per-task=1", "module load su2/8.6.0",
                 "export OMP_NUM_THREADS=1"):
        assert line in script, line
    recs = state(slurm)["cases"].values()
    assert all(r["backend"] == "slurm" and r["job_id"].isdigit() for r in recs)


def test_concurrency_limit_is_respected(tmp_path, fake_slurm):
    p = slurm_study(tmp_path, [1, 2, 3, 4, 5, 6], sleep=1.0, conc=2)
    assert run(p) == 0
    assert fake_slurm.max_running() == 2        # parallel, but never more than the limit


def test_node_failure_is_retried_on_next_apply(tmp_path, fake_slurm):
    p = slurm_study(tmp_path, [1, 2], sleep=3.0)
    rc = []
    t = threading.Thread(target=lambda: rc.append(run(p)))
    t.start()
    wait_until(lambda: any(j["state"] == "RUNNING" for j in fake_slurm.jobs().values()))
    victim = next(jid for jid, j in fake_slurm.jobs().items() if j["state"] == "RUNNING")
    fake_slurm.fail(victim)
    t.join(60)
    assert rc == [1]
    failed = [r for r in state(p)["cases"].values() if r["status"] == "failed"]
    assert len(failed) == 1 and "NODE_FAIL" in failed[0]["error"]
    assert sorted(c.action for c in plan(p).cases) == [RETRY, UNCHANGED]
    assert run(p) == 0
    assert len(fake_slurm.submissions()) == 3


def test_timeout_is_retried_after_raising_the_limit(tmp_path, fake_slurm):
    p = slurm_study(tmp_path, [1], sleep=4.0, time_limit="00:00:02")
    assert run(p) == 1
    rec = next(iter(state(p)["cases"].values()))
    assert rec["status"] == "failed" and "TIMEOUT" in rec["error"]
    p.write_text(p.read_text().replace('time_limit: "00:00:02"', 'time_limit: "00:01:00"'))
    assert [c.action for c in plan(p).cases] == [RETRY]   # backend settings don't change fingerprints
    assert run(p) == 0


def test_killed_apply_reattaches_to_still_running_jobs(tmp_path, fake_slurm):
    p = slurm_study(tmp_path, [1, 2, 3, 4], sleep=4.0, conc=2)
    proc = spawn_apply(p)
    wait_until(lambda: len(running_jobs(p)) == 2)
    os.kill(proc.pid, signal.SIGKILL)            # login-node session dies; jobs keep running
    proc.wait()
    alive = {r["job_id"] for r in running_jobs(p)}
    assert all(fake_slurm.jobs()[j]["state"] in ("PENDING", "RUNNING") for j in alive)
    acts = [c.action for c in plan(p).cases]
    assert acts.count(RESUME) == 2 and acts.count(CREATE) == 2
    assert all("will reattach" in c.reason for c in plan(p).cases if c.action == RESUME)
    assert run(p) == 0
    assert len(fake_slurm.submissions()) == 4    # each case submitted exactly once
    st = state(p)["cases"]
    assert alive <= {r["job_id"] for r in st.values()}
    assert all(r["status"] == "succeeded" for r in st.values())


def test_killed_apply_adopts_jobs_that_finished_meanwhile(tmp_path, fake_slurm):
    p = slurm_study(tmp_path, [1, 2, 3], sleep=1.5, conc=3)
    proc = spawn_apply(p)
    wait_until(lambda: len(running_jobs(p)) == 3)
    os.kill(proc.pid, signal.SIGKILL)
    proc.wait()
    ids = {r["job_id"] for r in running_jobs(p)}
    wait_until(lambda: all(fake_slurm.jobs()[j]["state"] == "COMPLETED" for j in ids))
    assert run(p) == 0
    assert len(fake_slurm.submissions()) == 3    # finished jobs were adopted, not rerun
    assert [r["status"] for r in results(p)] == ["succeeded"] * 3


def test_ctrl_c_cancels_jobs_and_next_apply_resubmits(tmp_path, fake_slurm):
    p = slurm_study(tmp_path, [1, 2], sleep=30.0, conc=2)
    proc = spawn_apply(p)
    wait_until(lambda: len(running_jobs(p)) == 2)
    ids = {r["job_id"] for r in running_jobs(p)}
    os.kill(proc.pid, signal.SIGINT)
    assert proc.wait(60) == 130
    assert {fake_slurm.jobs()[j]["state"] for j in ids} == {"CANCELLED"}
    assert {r["status"] for r in state(p)["cases"].values()} == {"interrupted"}
    p.write_text(p.read_text().replace("solver.py {{ x }} 0 30.0", "solver.py {{ x }} 0 0"))
    # editing the run command changes the fingerprint, so this is a rerun, not a resume
    assert {c.action for c in plan(p).cases} == {"rerun"}
    assert run(p) == 0
    assert len(fake_slurm.submissions()) == 4


def test_ctrl_c_then_resume_resubmits_cancelled_jobs(tmp_path, fake_slurm):
    p = slurm_study(tmp_path, [1, 2], sleep=3.0, conc=2)
    proc = spawn_apply(p)
    wait_until(lambda: len(running_jobs(p)) == 2)
    os.kill(proc.pid, signal.SIGINT)
    assert proc.wait(60) == 130
    assert {c.action for c in plan(p).cases} == {RESUME}
    assert run(p) == 0                           # cancelled jobs can't be reattached: resubmitted
    assert len(fake_slurm.submissions()) == 4


def test_finished_job_is_recognised_during_an_accounting_outage(tmp_path, fake_slurm):
    """Found on the real-SLURM run: with slurmdbd down, a finished job is gone from squeue and sacct
    errors, so simplan called it 'vanished' and failed a case that had succeeded."""
    p = slurm_study(tmp_path, [1, 2], sleep=1.0)
    p.write_text(p.read_text().replace("lost_after_seconds: 20", "lost_after_seconds: 3"))
    fake_slurm.spool.mkdir(parents=True, exist_ok=True)
    (fake_slurm.spool / "sacct_down").write_text("")
    assert run(p) == 0
    assert {r["status"] for r in state(p)["cases"].values()} == {"succeeded"}


def test_slurm_settings_are_validated(tmp_path):
    p = make_fake_study(tmp_path, [1])
    p.write_text(p.read_text().replace("backend: {kind: local, concurrency: 2}",
                                       "backend: {kind: slurm, partitoin: x}"))
    with pytest.raises(StudyError, match="partitoin"):
        load_study(p)
    p.write_text(p.read_text().replace("partitoin: x", "time_limit: '2 hours'"))
    with pytest.raises(StudyError, match="time_limit"):
        load_study(p)
    p.write_text(p.read_text().replace("kind: slurm, time_limit: '2 hours'", "kind: local, qos: x"))
    with pytest.raises(StudyError, match="only apply to kind: slurm"):
        load_study(p)
    p.write_text(p.read_text().replace("kind: local, qos: x", "kind: slurm, container: null, partition: null"))
    s = load_study(p)                            # null means "not set"
    p.write_text(p.read_text().replace("container: null", "cpus_per_task: 1").replace(
        'run: "python3', 'threads: 4, run: "python3'))
    with pytest.raises(StudyError, match="more than backend.cpus_per_task"):
        load_study(p)                            # found on the real-SLURM MPI run
    assert "container" not in s.backend and "partition" not in s.backend


@needs_su2
def test_su2_through_fake_slurm_matches_local_bit_for_bit(tmp_path, fake_slurm):
    a = make_su2_study(tmp_path / "local", [0, 6])
    b = to_slurm(make_su2_study(tmp_path / "slurm", [0, 6]))
    assert run(a) == 0 and run(b) == 0
    ra, rb = results(a), results(b)
    assert [r["case_id"] for r in ra] == [r["case_id"] for r in rb]
    for x, y in zip(ra, rb):
        assert x["CL"] == y["CL"] and x["CD"] == y["CD"]
