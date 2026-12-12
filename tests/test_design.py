"""Study parsing and the design of experiments (no solver needed)."""

import pytest

from simplan.study import StudyError, expand, load_study, normalize
from conftest import make_fake_study


def test_normalize_makes_numbers_stable():
    assert normalize(10.0) == 10 and isinstance(normalize(10.0), int)
    assert normalize(0.1 + 0.2) == 0.3


def test_full_factorial_of_lists(tmp_path):
    s = load_study(make_fake_study(tmp_path, [1, 2, 3], ys=[0, 1]))
    pts = expand(s)
    assert len(pts) == 6 and pts[0] == {"x": 1, "y": 0}


def test_range_with_num_and_step(tmp_path):
    s = load_study(make_fake_study(tmp_path, "{range: [0, 1], num: 5}", ys="{range: [0, 15], step: 5}"))
    xs = sorted({p["x"] for p in expand(s)})
    ys = sorted({p["y"] for p in expand(s)})
    assert xs == [0, 0.25, 0.5, 0.75, 1] and ys == [0, 5, 10, 15]


def test_range_without_num_needs_lhs(tmp_path):
    s = load_study(make_fake_study(tmp_path, "{range: [0, 1]}"))
    with pytest.raises(StudyError, match="latin_hypercube"):
        expand(s)


def test_latin_hypercube_is_stratified_and_seeded(tmp_path):
    p = make_fake_study(tmp_path, "{range: [0, 10]}", ys="[a, b]",
                        design="{latin_hypercube: {samples: 10, seed: 7}}")
    pts = expand(load_study(p))
    assert len(pts) == 10
    bins = sorted(int(pt["x"]) for pt in pts)        # one sample per 1-wide stratum
    assert bins == list(range(10))
    assert {pt["y"] for pt in pts} == {"a", "b"}
    assert pts == expand(load_study(p))               # same seed, same points


def test_unknown_key_is_reported(tmp_path):
    p = make_fake_study(tmp_path, [1])
    p.write_text(p.read_text() + "\nbogus: 1\n")
    with pytest.raises(StudyError, match="bogus"):
        load_study(p)


def test_placeholder_without_parameter_is_reported(tmp_path):
    from simplan.planner import make_plan
    from simplan.state import State
    p = make_fake_study(tmp_path, [1])
    (tmp_path / "case" / "notes.txt").write_text("{{ mach }}")
    s = load_study(p)
    with pytest.raises(StudyError, match="mach"):
        make_plan(s, State(s.state_dir))


def test_drift_output(tmp_path):
    from simplan.extract import extract
    (tmp_path / "history.csv").write_text('"Inner_Iter","CD"\n' + "".join(f"{i},{0.01 + 1e-4 * (i >= 5)}\n" for i in range(10)))
    out, errs = extract([{"name": "d", "from": "history", "column": "CD", "at": "drift", "window": 3},
                         {"name": "d9", "from": "history", "column": "CD", "at": "drift", "window": 9}],
                        tmp_path, "history.csv", "solver.log")
    assert not errs and out["d"] == 0 and abs(out["d9"] - 1e-4 / 0.0101) < 1e-12
