"""Load and validate a study file, and expand it into parameter points."""

from __future__ import annotations

import itertools
import random
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

import yaml

SCHEMA_VERSION = 1
IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
TOP_KEYS = {"name", "template", "solver", "mesh", "parameters", "design",
            "outputs", "checks", "backend"}


class StudyError(Exception):
    """A problem with the study file, explained for the user."""


def normalize(v: Any) -> Any:
    """Make numbers stable: 10.0 -> 10, 0.30000000000000004 -> 0.3."""
    if isinstance(v, bool):
        return v
    if isinstance(v, int):
        return v
    if isinstance(v, float):
        r = float(f"{v:.12g}")
        if r.is_integer() and abs(r) < 1e15:
            return int(r)
        return r
    return v


@dataclass
class Param:
    name: str
    values: Optional[list] = None   # discrete values (factorial)
    low: Optional[float] = None     # continuous range (LHS)
    high: Optional[float] = None


@dataclass
class Study:
    path: Path
    root: Path
    name: str
    template: Path
    solver: dict
    mesh: Optional[dict]
    parameters: dict
    design: dict
    outputs: list
    checks: list = field(default_factory=list)
    backend: dict = field(default_factory=dict)

    @property
    def state_dir(self) -> Path:
        return self.root / ".simplan"

    @property
    def runs_dir(self) -> Path:
        return self.root / "runs"


def _is_num(x: Any) -> bool:
    return isinstance(x, (int, float)) and not isinstance(x, bool)


def _parse_param(name: str, spec: Any) -> Param:
    if not IDENT.match(name):
        raise StudyError(f"parameter name '{name}' must be a plain identifier (letters, digits, _)")
    if isinstance(spec, list):
        if not spec:
            raise StudyError(f"parameter '{name}' has an empty list")
        return Param(name, values=[normalize(v) for v in spec])
    if isinstance(spec, dict):
        unknown = set(spec) - {"values", "range", "num", "step"}
        if unknown:
            raise StudyError(f"parameter '{name}': unknown key(s) {sorted(unknown)}; "
                             "use a list, or {range: [lo, hi], num: N | step: S}")
        if "values" in spec:
            return _parse_param(name, list(spec["values"]))
        if "range" not in spec:
            raise StudyError(f"parameter '{name}' needs 'range' or 'values'")
        rng = spec["range"]
        if not (isinstance(rng, list) and len(rng) == 2 and all(_is_num(x) for x in rng)):
            raise StudyError(f"parameter '{name}': range must be [low, high] numbers")
        lo, hi = float(rng[0]), float(rng[1])
        if lo > hi:
            raise StudyError(f"parameter '{name}': range low {lo} is above high {hi}")
        values = None
        if "num" in spec and "step" in spec:
            raise StudyError(f"parameter '{name}': give num or step, not both")
        if "num" in spec:
            n = spec["num"]
            if not isinstance(n, int) or n < 1:
                raise StudyError(f"parameter '{name}': num must be a positive integer")
            values = [lo] if n == 1 else [lo + (hi - lo) * i / (n - 1) for i in range(n)]
        elif "step" in spec:
            s = spec["step"]
            if not _is_num(s) or s <= 0:
                raise StudyError(f"parameter '{name}': step must be a positive number")
            k = int((hi - lo) / s + 1e-9)
            values = [lo + i * s for i in range(k + 1)]
        return Param(name, values=[normalize(v) for v in values] if values else None,
                     low=normalize(lo), high=normalize(hi))
    if isinstance(spec, (int, float, str, bool)):
        return Param(name, values=[normalize(spec)])
    raise StudyError(f"parameter '{name}': can't read {spec!r}")


def _parse_design(d: Any) -> dict:
    if d is None or d == "full_factorial":
        return {"kind": "full_factorial"}
    if isinstance(d, dict) and set(d) == {"latin_hypercube"}:
        o = d["latin_hypercube"] or {}
        samples = o.get("samples")
        seed = o.get("seed", 0)
        if not isinstance(samples, int) or samples < 1:
            raise StudyError("design.latin_hypercube.samples must be a positive integer")
        if not isinstance(seed, int):
            raise StudyError("design.latin_hypercube.seed must be an integer")
        return {"kind": "latin_hypercube", "samples": samples, "seed": seed}
    raise StudyError("design must be 'full_factorial' or {latin_hypercube: {samples: N, seed: S}}")


def _rel(root: Path, p: str, what: str, must_exist: bool = True, is_dir: bool = False) -> Path:
    path = (root / p).resolve()
    if must_exist and not path.exists():
        raise StudyError(f"{what} '{p}' not found (looked in {path})")
    if must_exist and is_dir and not path.is_dir():
        raise StudyError(f"{what} '{p}' must be a folder")
    return path


def load_study(path: Any) -> Study:
    path = Path(path).resolve()
    if not path.exists():
        raise StudyError(f"no study file at {path} (run `simplan init` to make one)")
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as e:
        raise StudyError(f"{path.name} is not valid YAML: {e}") from None
    if not isinstance(data, dict):
        raise StudyError(f"{path.name} must be a YAML mapping")
    unknown = set(data) - TOP_KEYS
    if unknown:
        raise StudyError(f"unknown top-level key(s) {sorted(unknown)}; allowed: {sorted(TOP_KEYS)}")
    root = path.parent

    name = data.get("name")
    if not isinstance(name, str) or not name.strip():
        raise StudyError("'name' is required")

    if "template" not in data:
        raise StudyError("'template' (the case folder to copy for every case) is required")
    template = _rel(root, str(data["template"]), "template", is_dir=True)

    solver = dict(data.get("solver") or {})
    kind = solver.get("kind")
    if kind == "su2":
        solver.setdefault("executable", "SU2_CFD")
        solver.setdefault("config", "case.cfg")
        if not (template / solver["config"]).is_file():
            raise StudyError(f"solver.config '{solver['config']}' not found in the template folder")
        solver.setdefault("history", "history.csv")
    elif kind == "command":
        if not isinstance(solver.get("run"), str):
            raise StudyError("solver.kind 'command' needs solver.run (the command line)")
        solver.setdefault("history", "history.csv")
        solver.setdefault("render", [])
        solver.setdefault("success_text", None)
    else:
        raise StudyError("solver.kind must be 'su2' (or 'command' for custom tools)")
    threads = solver.setdefault("threads", 1)
    if not isinstance(threads, int) or threads < 1:
        raise StudyError("solver.threads must be a positive integer")
    tmo = solver.get("timeout_minutes")
    if tmo is not None and (not _is_num(tmo) or tmo <= 0):
        raise StudyError("solver.timeout_minutes must be a positive number")

    params_raw = data.get("parameters")
    if not isinstance(params_raw, dict) or not params_raw:
        raise StudyError("'parameters' must be a non-empty mapping")
    parameters = {k: _parse_param(str(k), v) for k, v in params_raw.items()}

    mesh = data.get("mesh")
    if mesh is not None:
        if not isinstance(mesh, dict) or len({"file", "command"} & set(mesh)) != 1:
            raise StudyError("mesh needs exactly one of 'file' or 'command'")
        mesh = dict(mesh)
        if "file" in mesh:
            f = str(mesh["file"])
            if "{{" in f:   # e.g. grids/n0012_{{ grid }}.su2: checked per case at plan time
                mesh["file_template"] = f
                mesh["file"] = None
            else:
                mesh["file"] = _rel(root, f, "mesh.file")
        else:
            if not isinstance(mesh.get("output"), str):
                raise StudyError("mesh.command needs mesh.output (the mesh file it writes)")
            mesh["inputs"] = [_rel(root, str(p), "mesh input") for p in mesh.get("inputs", [])]
            mesh["parameters"] = list(mesh.get("parameters", []))
            for p in mesh["parameters"]:
                if p not in parameters:
                    raise StudyError(f"mesh.parameters lists '{p}', which is not a parameter")

    design = _parse_design(data.get("design"))

    outputs = data.get("outputs") or []
    if not isinstance(outputs, list):
        raise StudyError("'outputs' must be a list")
    seen = set()
    for o in outputs:
        if not isinstance(o, dict) or not IDENT.match(str(o.get("name", ""))):
            raise StudyError("each output needs a 'name' that is a plain identifier")
        if o["name"] in seen or o["name"] in parameters:
            raise StudyError(f"output name '{o['name']}' is repeated or clashes with a parameter")
        seen.add(o["name"])
        src = o.setdefault("from", "history")
        if src == "history":
            if "column" not in o:
                raise StudyError(f"output '{o['name']}' needs 'column'")
            if o.setdefault("at", "last") not in ("last", "max", "min", "drift", "band"):
                raise StudyError(f"output '{o['name']}': at must be last, max, min, drift or band")
            if o["at"] in ("drift", "band"):
                w = o.setdefault("window", 200)
                if not isinstance(w, int) or w < 1:
                    raise StudyError(f"output '{o['name']}': window must be a positive integer")
                fl = o.setdefault("floor", 0.0)
                if isinstance(fl, bool) or not isinstance(fl, (int, float)) or fl < 0:
                    raise StudyError(f"output '{o['name']}': floor must be a number >= 0")
        elif src == "log":
            if "regex" not in o:
                raise StudyError(f"output '{o['name']}' needs 'regex'")
        else:
            raise StudyError(f"output '{o['name']}': from must be 'history' or 'log'")

    checks = data.get("checks") or []
    for c in checks:
        if not isinstance(c, dict) or c.get("output") not in seen:
            raise StudyError("each check needs 'output' naming one of the outputs")
        if "min" not in c and "max" not in c:
            raise StudyError(f"check on '{c['output']}' needs min and/or max")

    # a key set to null (``container: null``) means "not set"
    backend = {k: v for k, v in dict(data.get("backend") or {}).items() if v is not None}
    backend.setdefault("kind", "local")
    if backend["kind"] not in ("local", "slurm"):
        raise StudyError("backend.kind must be 'local' or 'slurm'")
    conc = backend.setdefault("concurrency", 1)
    if not isinstance(conc, int) or conc < 1:
        raise StudyError("backend.concurrency must be a positive integer")
    if backend["kind"] == "slurm":
        from simplan.backends.slurm import validate

        def _err(msg):
            raise StudyError(msg)
        validate(backend, _err)
        cpt = backend.get("cpus_per_task")
        if cpt is not None and solver["threads"] > cpt:
            raise StudyError(f"solver.threads ({solver['threads']}) is more than backend.cpus_per_task ({cpt}): "
                             "each task would run more threads than it has cores. Make them equal.")
        if backend.get("container"):
            backend["container"] = dict(backend["container"])
            img = Path(str(backend["container"]["image"]))
            backend["container"]["image"] = img if img.is_absolute() else (root / img).resolve()
    elif set(backend) - {"kind", "concurrency"}:
        raise StudyError(f"backend: key(s) {sorted(set(backend) - {'kind', 'concurrency'})} "
                         "only apply to kind: slurm")

    return Study(path=path, root=root, name=name.strip(), template=template, solver=solver,
                 mesh=mesh, parameters=parameters, design=design, outputs=outputs,
                 checks=checks, backend=backend)


def expand(study: Study) -> list:
    """Turn parameters + design into a list of parameter points (dicts)."""
    params = list(study.parameters.values())
    names = [p.name for p in params]
    if study.design["kind"] == "full_factorial":
        for p in params:
            if p.values is None:
                raise StudyError(f"parameter '{p.name}' is a range with no num or step; "
                                 "add num/step, or use design: latin_hypercube")
        points = [dict(zip(names, combo)) for combo in itertools.product(*[p.values for p in params])]
    else:
        n = study.design["samples"]
        rng = random.Random(study.design["seed"])
        cols = {}
        for p in params:
            if p.low is None and len(p.values) == 1:
                cols[p.name] = [p.values[0]] * n
                continue
            perm = list(range(n))
            rng.shuffle(perm)
            col = []
            for i in range(n):
                u = (perm[i] + rng.random()) / n
                if p.low is not None:
                    col.append(normalize(p.low + u * (p.high - p.low)))
                else:
                    col.append(p.values[min(int(u * len(p.values)), len(p.values) - 1)])
            cols[p.name] = col
        points = [{k: cols[k][i] for k in names} for i in range(n)]
    unique, seen = [], set()
    for pt in points:
        key = tuple(sorted((k, repr(v)) for k, v in pt.items()))
        if key not in seen:
            seen.add(key)
            unique.append(pt)
    return unique
