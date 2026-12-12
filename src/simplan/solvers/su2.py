"""SU2 adapter: render the config, build the command, judge success."""

from __future__ import annotations

import os
import re
import shutil
from pathlib import Path

from simplan.render import render
from simplan.study import StudyError, Study

HISTORY = "history.csv"


def find_executable(study: Study) -> Path:
    spec = os.environ.get("SIMPLAN_SU2_CFD") or study.solver["executable"]
    if "/" in spec or "\\" in spec:
        p = (study.root / spec).resolve()
        if p.is_file():
            return p
        raise StudyError(f"SU2 executable not found at {p}")
    found = shutil.which(spec)
    if not found:
        raise StudyError(f"'{spec}' is not on your PATH. Install SU2 (https://su2code.github.io/download.html) "
                         "and add its bin folder to PATH, set solver.executable to its full path, "
                         "or set the SIMPLAN_SU2_CFD environment variable.")
    return Path(found).resolve()


def set_key(text: str, key: str, value: str) -> str:
    pat = re.compile(rf"^[ \t]*{re.escape(key)}[ \t]*=.*$", re.M)
    if pat.search(text):
        return pat.sub(f"{key}= {value}", text)
    if not text.endswith("\n"):
        text += "\n"
    return text + f"{key}= {value}\n"


def render_config(template_text: str, params: dict, mesh_name: str | None, cfg_name: str) -> str:
    text = render(template_text, params, f"template {cfg_name}")
    if mesh_name:
        text = set_key(text, "MESH_FILENAME", mesh_name)
    text = set_key(text, "TABULAR_FORMAT", "CSV")
    text = set_key(text, "CONV_FILENAME", "history")
    return text


def command(exe: Path, cfg_name: str, threads: int) -> list:
    cmd = [str(exe)]
    if threads > 1:
        cmd += ["-t", str(threads)]
    return cmd + [cfg_name]


def judge(returncode: int, log_text: str) -> tuple:
    if returncode != 0:
        return False, f"SU2 exited with code {returncode} (see solver.log)"
    if "Exit Success" not in log_text:
        return False, "SU2 did not report 'Exit Success' (see solver.log)"
    return True, ""
