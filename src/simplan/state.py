"""Versioned state file and the apply lock."""

from __future__ import annotations

import json
import os
import shutil
import socket
import sys
import time
import uuid
from pathlib import Path

STATE_FORMAT = 1


def now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S%z")


def atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".tmp{os.getpid()}")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


class State:
    """`.simplan/state.json`: one record per case, a serial that rises on every write,
    and a snapshot in `.simplan/history/` at the start and end of every apply."""

    def __init__(self, state_dir: Path, study_name: str = ""):
        self.dir = state_dir
        self.path = state_dir / "state.json"
        if self.path.exists():
            self.data = json.loads(self.path.read_text(encoding="utf-8"))
            if self.data.get("format") != STATE_FORMAT:
                raise RuntimeError(f"{self.path} has format {self.data.get('format')}, "
                                   f"this simplan reads format {STATE_FORMAT}")
        else:
            self.data = {"format": STATE_FORMAT, "lineage": str(uuid.uuid4()), "serial": 0,
                         "study": study_name, "updated": None, "cases": {}}

    @property
    def cases(self) -> dict:
        return self.data["cases"]

    @property
    def serial(self) -> int:
        return self.data["serial"]

    def save(self) -> None:
        self.data["serial"] += 1
        self.data["updated"] = now()
        atomic_write(self.path, json.dumps(self.data, indent=1, sort_keys=True))

    def snapshot(self, tag: str) -> Path:
        dest = self.dir / "history" / f"state-{self.serial:06d}-{tag}.json"
        atomic_write(dest, json.dumps(self.data, indent=1, sort_keys=True))
        return dest

    def records_for_point(self, point_key: str) -> list:
        recs = [dict(r, case_id=cid) for cid, r in self.cases.items() if r.get("point_key") == point_key]
        return sorted(recs, key=lambda r: r.get("started") or "")


def pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if sys.platform == "win32":
        import ctypes
        k = ctypes.windll.kernel32
        h = k.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return False
        code = ctypes.c_ulong()
        ok = k.GetExitCodeProcess(h, ctypes.byref(code))
        k.CloseHandle(h)
        return bool(ok) and code.value == 259  # STILL_ACTIVE
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


class LockError(RuntimeError):
    pass


def lock_holder(state_dir: Path):
    """Return the lock's info if a live process holds it, else None."""
    p = state_dir / "apply.lock"
    try:
        info = json.loads(p.read_text())
    except (OSError, ValueError):
        return None
    if info.get("host") == socket.gethostname() and not pid_alive(int(info.get("pid", -1))):
        return None
    return info


class ApplyLock:
    def __init__(self, state_dir: Path):
        self.path = state_dir / "apply.lock"
        self.held = False

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        info = {"pid": os.getpid(), "host": socket.gethostname(), "started": now()}
        try:
            fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            with os.fdopen(fd, "w") as f:
                json.dump(info, f)
        except FileExistsError:
            holder = lock_holder(self.path.parent)
            if holder is not None:
                raise LockError(f"another apply is running (pid {holder.get('pid')} on "
                                f"{holder.get('host')}, since {holder.get('started')}). "
                                f"If that is wrong, delete {self.path}.") from None
            atomic_write(self.path, json.dumps(info))  # stale lock from a crash
        self.held = True
        return self

    def __exit__(self, *exc):
        if self.held:
            try:
                self.path.unlink()
            except OSError:
                pass
        return False
