"""Download the TMR NACA 0012 grids used here (SU2 format, from su2code/TestCases) and verify them."""

import hashlib
import sys
import urllib.request
from pathlib import Path

BASE = "https://raw.githubusercontent.com/su2code/TestCases/master/rans/naca0012/"
GRIDS = {
    "n0012_225-65.su2": "20dfc96875b1d1a8377c2e64248b6ee42a1ecf525c50d822fb5f539d06d68d15",
    "n0012_449-129.su2": "2e7d2feeb9832d3d16ed6867a3dc16d9e1ec045cf3d4a89ebfb506bcac9571d2",
}
DIR = Path(__file__).resolve().parent / "grids"


def sha(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def main() -> int:
    DIR.mkdir(parents=True, exist_ok=True)
    for name, want in GRIDS.items():
        dest = DIR / name
        if dest.exists() and sha(dest) == want:
            print(f"present: {dest}")
            continue
        print(f"downloading {BASE + name}")
        urllib.request.urlretrieve(BASE + name, dest)
        if sha(dest) != want:
            print(f"checksum mismatch for {name}; the upstream file changed. Not using it.", file=sys.stderr)
            return 1
        print(f"ok: {dest}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
