"""Run each case as a subprocess on this machine."""

from __future__ import annotations

import subprocess
import time


class LocalBackend:
    kind = "local"

    def __init__(self, study):
        self.timeout_s = (study.solver.get("timeout_minutes") or 0) * 60 or None

    def launch(self, case_id: str, d, cmd, env, shell: bool, log_name: str):
        log = open(d / log_name, "w")
        p = subprocess.Popen(cmd, cwd=d, stdout=log, stderr=subprocess.STDOUT, env=env, shell=shell)
        return {"proc": p, "log": log, "t0": time.time()}

    def info(self, handle) -> dict:
        return {}

    def wait(self, handle, abort) -> tuple:
        """Return (exit code or None, error text)."""
        p = handle["proc"]
        try:
            while True:
                rc = p.poll()
                if rc is not None:
                    return rc, ""
                if abort.is_set():
                    self.cancel(handle)
                    return None, "stopped by Ctrl-C"
                if self.timeout_s and time.time() - handle["t0"] > self.timeout_s:
                    p.kill()
                    p.wait()
                    return None, f"timed out after {self.timeout_s / 60:g} min"
                time.sleep(0.2)
        finally:
            handle["log"].close()

    def cancel(self, handle) -> None:
        """Stop the solver and make sure it is gone (no orphaned solver processes)."""
        p = handle["proc"]
        try:
            p.terminate()
            p.wait(timeout=10)
        except subprocess.TimeoutExpired:
            p.kill()
            p.wait()
        except OSError:
            pass
