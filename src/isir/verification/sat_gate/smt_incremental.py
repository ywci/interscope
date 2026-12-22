# src/isir/verification/sat_gate/smt_incremental.py
#
# Incremental z3 sessions for the SAT gate: the design-level preamble
# (declarations + the transition relation + environment assumptions) is sent
# once; each property's query is a push/check/pop cycle, so repeated queries
# share one solver process instead of re-declaring everything per call.
#
# z3's stdout is block-buffered when piped, so the process is wrapped in a
# pseudo-tty (`script -q /dev/null`) when available, making responses
# line-buffered; a reader thread + per-round timeout keeps a broken session
# from hanging the caller.

import queue
import re
import subprocess
import threading
import time
import weakref
from typing import Dict, List, Optional, Tuple

_READY = "__IS_DONE__"


def _kill_proc(proc) -> None:
    try:
        if proc.poll() is None:
            proc.kill()
    except Exception:
        pass


class SmtSession:
    """A `z3 -in` subprocess with a fixed preamble and push/pop queries."""

    def __init__(self, preamble: List[str], logic: str = "QF_ABV",
                 timeout: int = 60) -> None:
        self.timeout = timeout
        self._queue: "queue.Queue[str]" = queue.Queue()
        # Plain pipes: z3 -in flushes after each response (verified), and the
        # pty wrapper (`script`) is unavailable in sandboxed environments
        # (openpty denied), so keep the subprocess unadorned.
        self._proc = subprocess.Popen(
            ["z3", "-in"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True, bufsize=1)
        self._reader = threading.Thread(target=self._read_loop, daemon=True)
        self._reader.start()
        header = f"(set-logic {logic})\n" + "\n".join(preamble) + "\n"
        self._write(header)
        weakref.finalize(self, _kill_proc, self._proc)

    def _write(self, text: str) -> None:
        try:
            assert self._proc.stdin is not None
            self._proc.stdin.write(text)
            self._proc.stdin.flush()
        except (BrokenPipeError, OSError):
            self._queue.put(None)  # mark the session dead

    def _read_loop(self) -> None:
        assert self._proc.stdout is not None
        for line in self._proc.stdout:
            self._queue.put(line)
        self._queue.put(None)  # EOF sentinel: the session is dead

    def _collect(self, want_ready: bool) -> str:
        out: List[str] = []
        deadline = time.monotonic() + self.timeout + 5.0
        while time.monotonic() < deadline:
            try:
                line = self._queue.get(timeout=1.0)
            except queue.Empty:
                continue
            if line is None:
                break  # EOF: the solver process died; return what we have
            out.append(line)
            if want_ready and _READY in line:
                break
        return "".join(out)

    def _roundtrip(self, body: str) -> str:
        self._write(f"(push 1)\n{body}\n(pop 1)\n(echo \"{_READY}\")\n")
        return self._collect(want_ready=True)

    def check(self, asserts: List[str]) -> str:
        body = "\n".join(asserts) + "\n(check-sat)"
        out = self._roundtrip(body)
        if "unsat" in out:
            return "unsat"
        if "sat" in out:
            return "sat"
        return "unknown"

    def model(self, asserts: List[str],
              names: Dict[str, str]) -> Tuple[str, Optional[Dict[str, int]]]:
        """`names` maps parse keys to SMT terms (variables or `(select ...)`
        expressions); the values come back under those keys."""
        body = "\n".join(asserts) + "\n(check-sat)\n(get-value (" + \
            " ".join(f"{v}" for v in names.values()) + "))"
        out = self._roundtrip(body)
        status = "unsat" if "unsat" in out else ("sat" if "sat" in out else "unknown")
        values: Dict[str, int] = {}
        if status == "sat":
            for key, var in names.items():
                m = re.search(rf"\({re.escape(var)}\s+(_ bv\d+ \d+|#b[01]+|#x[0-9a-fA-F]+)\)", out)
                if m:
                    tok = m.group(1)
                    if tok.startswith("_ bv"):
                        values[key] = int(tok.split()[1])
                    elif tok.startswith("#x"):
                        values[key] = int(tok[2:], 16)
                    else:
                        values[key] = int(tok[2:], 2)
        return status, values or None

    def push_scope(self) -> None:
        """Open a property-level scope: all subsequent query roundtrips nest
        inside it until pop_scope()."""
        self._write("(push 1)\n")

    def pop_scope(self) -> None:
        self._write("(pop 1)\n")

    def close(self) -> None:
        try:
            self._write("(exit)\n")
        except Exception:
            pass
        try:
            self._proc.wait(timeout=5)
        except Exception:
            self._proc.kill()
