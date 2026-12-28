# src/isir/verification/sat_gate/drat_trim.py
#
# Optional external DRAT check via drat-trim (C, Marijn Heule / Nathan Wetzler).
# The pure-Python ``drat.check_drat`` is auditable and fine for small/medium
# proofs (~80 us/line), but a big memory-CNF proof can have millions of lines.
# drat-trim validates the same DRAT proof in ~1 min.
#
# Source: third_party/drat-trim/drat-trim.c (its own third_party sub-folder;
# installed/built by install.sh).  Binary search order: $ISIR_DRAT_TRIM,
# third_party/drat-trim/drat-trim, build/drat-trim, PATH.

import os
import shutil
import subprocess
from pathlib import Path
from typing import List, Optional, Sequence

_ROOT = Path(__file__).resolve().parents[4]
_SRC = _ROOT / "third_party" / "drat-trim" / "drat-trim.c"
_BIN = _ROOT / "build" / "drat-trim"
_DIR_BIN = _ROOT / "third_party" / "drat-trim" / "drat-trim"


def _find_binary() -> Optional[str]:
    env = os.environ.get("ISIR_DRAT_TRIM")
    if env and Path(env).exists():
        return env
    if _DIR_BIN.exists():
        return str(_DIR_BIN)
    if _BIN.exists():
        return str(_BIN)
    w = shutil.which("drat-trim")
    if w:
        return w
    return None


def ensure_binary() -> Optional[str]:
    """Return the drat-trim binary path, compiling the vendored source if needed."""
    b = _find_binary()
    if b:
        return b
    if not _SRC.exists():
        return None
    try:
        _BIN.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(["cc", "-O3", "-o", str(_BIN), str(_SRC), "-lm"],
                       check=True, capture_output=True, timeout=300)
        return str(_BIN) if _BIN.exists() else None
    except Exception:  # noqa: BLE001
        return None


def verify_drat_trim(formula: Sequence[Sequence[int]],
                     assumptions: Sequence[int],
                     proof_lines: List[str],
                     timeout: int = 1800) -> Optional[bool]:
    """Independent DRAT check with the drat-trim binary.

    Returns True/False on a verdict, or None when the tool is unavailable
    (caller should then fall back to the Python checker).
    """
    b = ensure_binary()
    if not b:
        return None
    import tempfile

    try:
        with tempfile.TemporaryDirectory(prefix="drat_trim_") as td:
            cnf_path = Path(td) / "f.cnf"
            prf_path = Path(td) / "p.drat"
            nv = 0
            for c in formula:
                for l in c:
                    if abs(l) > nv:
                        nv = abs(l)
            for a in assumptions:
                nv = max(nv, abs(a))
            with open(cnf_path, "w") as f:
                f.write(f"p cnf {nv} {len(formula) + len(assumptions)}\n")
                for c in formula:
                    f.write(" ".join(map(str, c)) + " 0\n")
                for a in assumptions:
                    f.write(f"{a} 0\n")
            with open(prf_path, "w") as f:
                f.writelines(line + "\n" for line in proof_lines)
            proc = subprocess.run([b, str(cnf_path), str(prf_path)],
                                  capture_output=True, text=True, timeout=timeout)
            out = proc.stdout or ""
            return ("s VERIFIED" in out)
    except Exception:  # noqa: BLE001
        return None
