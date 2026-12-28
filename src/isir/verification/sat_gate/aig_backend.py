# src/isir/verification/sat_gate/aig_backend.py
#
# AIG-based sat-gating: take the bit-blast CNF (compile_dyn), convert it to an
# And-Inverter Graph (AIGER), and solve satisfiability with ABC (yosys-abc)
# instead of CaDiCaL/z3.  Opt-in via GateConfig.aig_backend_enabled.

from __future__ import annotations

import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import List, Optional
from isir.verification.sat_gate import aiger


def cnf_to_aiger(cnf) -> bytes:
    """Build an AIGER whose (bad) output is the conjunction of all CNF clauses.

    CNF variable ``v`` (1..V) maps to AIGER input ``v`` (literal 2v / 2v+1).
    The output is AND-of-(OR of literals); an empty clause (always false)
    yields a constant-0 bad output.
    """
    V = cnf.next_var - 1
    net: dict = dict(M=V, I=V, L=0, O=0, A=0, B=1, C=0, J=0, F=0,
                     latch_next=[], outputs=[], bad=[0], constraints=[],
                     justice=[], fairness=[], ands=[], symbols={})
    conj: Optional[int] = None
    for clause in cnf.clauses:
        if not clause:
            # empty clause: formula is false -> bad output constant 0
            return aiger.write(_constant_aig(V, val=0))
        lits = [2 * abs(l) if l > 0 else 2 * abs(l) + 1 for l in clause]
        or_lit = aiger._lit_or(net, lits)
        conj = or_lit if conj is None else aiger._add_and(net, conj, or_lit)
    net["bad"] = [conj if conj is not None else 0]
    net["A"] = len(net["ands"])
    net["M"] = net["I"] + net["L"] + net["A"]
    return aiger.write(net)


def _constant_aig(V: int, val: int) -> dict:
    net = dict(M=V, I=V, L=0, O=0, A=0, B=1, C=0, J=0, F=0,
               latch_next=[], outputs=[], bad=[val], constraints=[],
               justice=[], fairness=[], ands=[], symbols={})
    return net


def sat_via_abc(aig_bytes: bytes, abc: Optional[str] = None,
                timeout: int = 120) -> str:
    """Solve the AIGER with ABC ``sat``; returns ``sat``/``unsat``/``unknown``."""
    abc = abc or shutil.which("yosys-abc")
    if not abc:
        return "unknown"
    with tempfile.NamedTemporaryFile("wb", suffix=".aig", delete=False) as f:
        f.write(aig_bytes)
        path = Path(f.name)
    try:
        proc = subprocess.run(
            [abc, "-c", f'read_aiger "{path}"; sat'],
            capture_output=True, text=True, timeout=timeout)
        out = proc.stdout + proc.stderr
    except Exception:
        return "unknown"
    finally:
        try:
            path.unlink()
        except OSError:
            pass
    lo = out.lower()
    if "unsatisfiable" in lo or "the network is unsatisfiable" in lo:
        return "unsat"
    if "satisfiable" in lo and "unsatisfiable" not in lo:
        return "sat"
    return "unknown"


def _ric3_binary() -> Optional[str]:
    """Locate the rIC3 binary (third_party/bin in any ancestor, then PATH)."""
    import os
    for parent in Path(__file__).resolve().parents:
        for n in ("ric3", "rIC3"):
            c = parent / "third_party" / "bin" / n
            if c.is_file() and os.access(c, os.X_OK):
                return str(c)
    for n in ("ric3", "rIC3"):
        found = shutil.which(n)
        if found:
            return found
    return None


def _parse_ric3_verdict(out: str) -> str:
    for line in out.splitlines():
        t = line.strip()
        if not t or t.startswith("[INFO"):
            continue
        tu = t.upper()
        if "UNSAT" in tu:
            return "unsat"
        if "SAT" in tu:
            return "sat"
        if "UNKNOWN" in tu:
            return "unknown"
    return "unknown"


def sat_via_ric3(aig_bytes: bytes, timeout: int = 120) -> str:
    """Solve the AIGER with rIC3 (``--engine ic3``); sat/unsat/unknown."""
    ric3 = _ric3_binary()
    if not ric3:
        return "unknown"
    with tempfile.NamedTemporaryFile("wb", suffix=".aig", delete=False) as f:
        f.write(aig_bytes)
        path = Path(f.name)
    try:
        proc = subprocess.run(
            [ric3, str(path), "--engine", "ic3"],
            capture_output=True, text=True, timeout=timeout)
        out = proc.stdout + proc.stderr
    except Exception:
        return "unknown"
    finally:
        try:
            path.unlink()
        except OSError:
            pass
    return _parse_ric3_verdict(out)


def sat_via_aig(aig_bytes: bytes, timeout: int = 120) -> str:
    import warnings
    warnings.warn("sat_via_aig is deprecated; use the CNF/SMT route",
                  DeprecationWarning, stacklevel=2)
    r = sat_via_ric3(aig_bytes, timeout)
    if r != "unknown":
        return r
    return sat_via_abc(aig_bytes, timeout=timeout)


def base_entail_aig(init, inv_pred, widths) -> str:
    """BASE_ENTAIL via AIG: ``unsat`` means Init entails Inv."""
    from isir.verification.sat_gate.compile_dyn import compile_base_entail
    blaster = compile_base_entail(init, inv_pred, widths)
    return sat_via_aig(blaster.to_aiger())


def ind_step_aig(inv_pred, transitions, widths) -> str:
    """IND_STEP via AIG: ``unsat`` means Inv is preserved by T."""
    from isir.verification.sat_gate.compile_dyn import compile_ind_step
    blaster = compile_ind_step(inv_pred, transitions, widths)
    return sat_via_aig(blaster.to_aiger())


def sequential_aiger(transitions, widths, bad_pred):
    """Emit the ISIR transition system as a SEQUENTIAL AIGER for invariant
    mining: state signals become latches, their next-state functions become
    latch nexts, non-state signals become inputs, and the bad output is
    ``not bad_pred``.  Returns ``(aiger_bytes, num_inputs, num_latches,
    latch_syms)`` where ``latch_syms[k] == (signal_name, bit)`` for latch k.

    Unlike ``to_aiger()`` (a 0-latch combinational SAT query), this is the
    clean ISIR->AIGER (no async2sync) that ABC ``pdr`` / rIC3 can mine for
    ISIR-state inductive invariants (the B7 root-cause fix).
    """
    from isir.verification.sat_gate.bitblast import BitBlaster
    from isir.verification.sat_gate.compile_dyn import lower_term, lower_pred
    from isir.verification.sat_gate import aiger

    blaster = BitBlaster()
    rec = blaster.aig
    state_names = list(transitions.keys())
    latch_next = []
    for name in state_names:
        w = widths[name]
        blaster.symbols.intern(name, w)                 # latch bits
        nxt = lower_term(transitions[name], blaster, widths)
        latch_next.extend([rec._lit(v) for v in nxt])   # T AIG literals
    bad_var = lower_pred(bad_pred, blaster, widths)
    bad_lit = rec._lit(bad_var) ^ 1                     # ¬Inv

    syms = dict(blaster.symbols._var_to_sym)
    state_vars = set()
    for name in state_names:
        w = widths[name]
        state_vars.update(range(blaster.symbols._base[name],
                                blaster.symbols._base[name] + w))
    input_vars = sorted(v for v in syms if v not in state_vars)
    latch_vars = []
    for name in state_names:
        w = widths[name]
        base = blaster.symbols._base[name]
        latch_vars.extend(range(base, base + w))

    I = len(input_vars)
    L = len(latch_vars)
    final = {}
    for i, v in enumerate(input_vars):
        final[v] = i + 1
    for i, v in enumerate(latch_vars):
        final[v] = I + 1 + i
    idx = I + L
    for (out, _r0, _r1) in rec.and_nodes:
        if out not in final:
            idx += 1
            final[out] = idx

    def renum(lit):
        if lit in (0, 1):
            return lit
        return (final[lit >> 1] << 1) | (lit & 1)

    ln = [renum(l) for l in latch_next]
    A = len(rec.and_nodes)
    net = dict(M=I + L + A, I=I, L=L, O=0, A=A, B=1, C=0, J=0, F=0,
               latch_next=ln, outputs=[], bad=[renum(bad_lit)],
               constraints=[], justice=[], fairness=[], ands=[], symbols={})
    for (out, r0, r1) in rec.and_nodes:
        x, y = renum(r0), renum(r1)
        if x < y:
            x, y = y, x
        net["ands"].append((final[out] << 1, x, y))
    latch_syms = [syms[v] for v in latch_vars]
    return aiger.write(net), I, L, latch_syms


def mine_isir_invariants(transitions, widths, bad_pred, timeout: int = 120):
    """Mine ISIR-state inductive invariants for ``bad_pred``.

    Emits the sequential ISIR->AIGER, runs ABC ``pdr -d -I``, and translates the
    ``.pla`` clauses back to ISIR predicate strings (negated cubes over the
    state signals).  Returns a list of candidate predicates (empty for a
    directly-inductive property, which needs no strengthening).
    """
    import subprocess
    import tempfile
    from pathlib import Path
    from isir.verification.sat_gate.ic3_clause_mining import parse_pla

    aig_bytes, _I, _L, latch_syms = sequential_aiger(transitions, widths,
                                                     bad_pred)
    td = Path(tempfile.mkdtemp())
    f = td / "seq.aig"
    f.write_bytes(aig_bytes)
    try:
        subprocess.run(["yosys-abc", "-c", f'read_aiger "{f}"; pdr -d -v -l'],
                       capture_output=True, text=True, timeout=timeout)
    except Exception:
        return []
    pla = f.with_name(f.stem + "_inv.pla")
    if not pla.exists():
        return []
    _ilb, clauses = parse_pla(pla.read_text())
    # .ilb entries are ABC latch names "lo<idx>"; map each PLA column to the
    # actual latch index, then to (signal, bit).
    latch_idx = [int(n[2:]) for n in _ilb]
    cands = []
    for cube in clauses:
        lits = []
        for k, ch in enumerate(cube):
            if ch == "-" or k >= len(latch_idx):
                continue
            name, bit = latch_syms[latch_idx[k]]
            val = "0" if ch == "1" else "1"   # negated cube literal
            lits.append(f"(eq (slice (read {name}) {bit} {bit}) {val})")
        if lits:
            cands.append("(or " + " ".join(lits) + ")" if len(lits) > 1 else lits[0])
    return cands
