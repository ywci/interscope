# src/isir/verification/sat_gate/ic3_clause_mining.py
#
# Name-aware translation of ABC PDR invariant dumps into Houdini candidates.
#
# ABC `pdr -d -v -l` (after the `fold` that constraints need) writes a .pla
# whose `.ilb lo<k>` entries are latch indices of the folded network.  `fold`
# renames latches (lo0..), so a wrapper snapshots the pre-fold latch symbol
# table (latch index -> name) before the rename and maps `lo<k>` ordinally.

import re
from typing import Dict, List, Optional
from isir.verification.sat_gate.isir_bridge import initial_values, transitions_of, widths_of


def parse_aiger_latch_symbols(text: str) -> Dict[int, str]:
    """Pre-fold latch symbol table: ``l<idx> <name>`` lines -> {idx: name}."""
    out: Dict[int, str] = {}
    for line in text.splitlines():
        m = re.match(r"l(\d+)\s+(.*\S)\s*$", line)
        if m:
            out[int(m.group(1))] = m.group(2)
    return out


def parse_pla(text: str):
    """Return ``(ilb_names, clauses)`` from an ABC `.pla` invariant dump."""
    ilb: List[str] = []
    clauses: List[str] = []
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith(".ilb"):
            ilb = line.split()[1:]
            continue
        if line.startswith("."):
            continue
        parts = line.split()
        if parts and set(parts[0]) <= set("01-"):
            clauses.append(parts[0])
    return ilb, clauses


def _bit_predicate(name: str, value: str, rtl_of_isir: Dict[str, str]):
    """``Reg_Wb_count[0]`` -> ``(eq (slice (read wb_count) 0 0) 1/0)``."""
    m = re.match(r"(.+)\[(\d+)\]\s*$", name)
    if m:
        base, bit = m.group(1), int(m.group(2))
    else:
        base, bit = name, 0     # 1-bit latch has no [i] suffix
    row = None
    for isir_name, rtl_name in rtl_of_isir.items():
        if rtl_name == base:
            row = isir_name
            break
    if row is None:
        return None
    return f"(eq (slice (read {row}) {bit} {bit}) {1 if value == '1' else 0})"


def name_aware_candidates(aig_text: str, pla_text: str,
                          rtl_of_isir: Dict[str, str],
                          negate_cube: bool = True,
                          ghost_by_latch_index: Optional[dict] = None,
                          fold_latch_index: Optional[int] = None,
                          fold_latch_value: str = "0"
                          ) -> List[str]:
    """Translate .pla clauses to ISIR predicates via the ordinal latch map.

    ``rtl_of_isir`` maps ISIR state name -> RTL register name (e.g. from
    ``verify._rtl_signal_map``: ``wb_count -> Reg_Wb_count``).  ``lo<k>`` is
    mapped to the pre-fold latch symbol at index k.  Clauses referencing an
    unmapped latch are skipped (a wrong mapping is caught by the gate's
    induction/T3 check).
    """
    latch_names = parse_aiger_latch_symbols(aig_text)
    ilb, clauses = parse_pla(pla_text)
    idx = []
    for nm in ilb:
        m = re.match(r"lo(\d+)$", nm)
        idx.append(int(m.group(1)) if m else None)

    ghost_by_latch_index = ghost_by_latch_index or {}
    out = []
    for cube in clauses:
        lits = []
        for pos, ch in enumerate(cube):
            if ch == "-":
                continue
            k = idx[pos] if pos < len(idx) else None
            val = ch if not negate_cube else ("0" if ch == "1" else "1")
            if k in ghost_by_latch_index:
                g = ghost_by_latch_index[k]
                lits.append(f"(eq (read {g}) {1 if val == '1' else 0})")
                continue
            if fold_latch_index is not None and k == fold_latch_index:
                # ABC fold's constraint latch is init 0 and (constraints hold)
                # stays 0; a literal equal to that value is trivially true.
                if val == fold_latch_value:
                    lits = "SAT"
                    break
                continue   # false literal -> drop from the disjunction
            if k is None or k not in latch_names:
                lits = None
                break
            p = _bit_predicate(latch_names[k], val, rtl_of_isir)
            if p is None:
                lits = None
                break
            lits.append(p)
        if lits is None or lits == "SAT":
            continue
        if not lits:
            out.append("true")
            continue
        pred = lits[0]
        for p in lits[1:]:
            pred = f"(or {pred} {p})"
        out.append(pred)
    return out


def run_abc_pdr_invariant(aig_path, timeout: int = 120) -> Optional[str]:
    """Run ``yosys-abc 'read_aiger …; fold; pdr -d -v -l'`` → .pla text.

    `fold` (needed for constraints) renames latches to lo<k>; the pre-fold
    symbol table must be captured from the AIGER text before this call
    (that is the "name-aware wrapper").
    """
    import shutil
    import subprocess
    from pathlib import Path

    abc = shutil.which("yosys-abc")
    if not abc:
        return None
    aig_path = Path(aig_path)
    try:
        subprocess.run(
            [abc, "-c", f'read_aiger "{aig_path}"; fold; pdr -d -v -l'],
            capture_output=True, text=True, timeout=timeout)
    except Exception:
        return None
    pla = aig_path.with_name(aig_path.stem + "_inv.pla")
    if not pla.exists():
        return None
    return pla.read_text()


def parse_aiger_vmap(text: str):
    """Parse ``write_aiger -vmap`` text: latch idx -> (kind, name)."""
    out = {}
    for line in text.splitlines():
        parts = line.split(None, 3)
        if len(parts) >= 3 and parts[0] in ("latch", "invlatch"):
            try:
                idx = int(parts[1])
            except ValueError:
                continue
            name = parts[3].strip() if len(parts) > 3 else ""
            out[idx] = (parts[0], name)
    return out


def parse_rtlil_latch_defs(text: str):
    """Map RTLIL ``$_FF_`` Q-wire comment-name -> D source signal name.

    Returns {wire_comment_name: d_name} for FFs whose D is a plain wire
    (e.g. ``\\rst_n``) — those can become ghost state bits.
    """
    import re

    wire_name = {}
    for m in re.finditer(r"^\s*wire(?:\s+width\s+\d+)?\s+(\S+)\s+#\s*(.+?)\s*$",
                         text, re.M):
        wire_name[m.group(1)] = m.group(2).strip()

    out = {}
    for m in re.finditer(r"^\s*cell \$_FF_ [^\n]*\n(.*?)^\s*end\s*$", text,
                         re.M | re.S):
        body = m.group(1)
        dm = re.search(r"connect \\D (\S+)", body)
        qm = re.search(r"connect \\Q (\S+)", body)
        if not dm or not qm:
            continue
        d_wire = dm.group(1)
        q_wire = qm.group(1)
        q_name = wire_name.get(q_wire, "")
        # D's name: the comment after the connect line (e.g. "\D \rst_n")
        cm = re.search(re.escape(d_wire) + r"\s+#\s*\\D\s+(.+?)\s*$", body,
                       re.M)
        d_name = cm.group(1).strip() if cm else wire_name.get(d_wire, "")
        d_name = d_name.lstrip("\\").strip()
        if q_name and d_name:
            out[q_name] = d_name
    return out


def _assert_condition_names(rtlil_text: str):
    """Comment-names of wires that are the assert-cell A (condition)."""
    import re
    names = set()
    wire_name = {}
    for m in re.finditer(r"^\s*wire(?:\s+width\s+\d+)?\s+(\S+)\s+#\s*(.+?)\s*$",
                         rtlil_text, re.M):
        wire_name[m.group(1)] = m.group(2).strip()
    for m in re.finditer(r"^\s*cell \$assert [^\n]*\n(.*?)^\s*end\s*$",
                         rtlil_text, re.M | re.S):
        am = re.search(r"connect \\A (\S+)", m.group(1))
        if am:
            w = wire_name.get(am.group(1))
            if w:
                names.add(w)
    return names


def ghost_state_for_latches(vmap_text: str, rtlil_text: str, widths: dict,
                            prefix: str = "__houdini_l",
                            assert_predicate: Optional[str] = None):
    """Ghost vars for unmatched latches.

    - latches whose RTLIL D is a plain signal -> transition ``(read <signal>)``
      (e.g. delayed rst_n);
    - latches that are the A input of an $assert cell (the registered assert
      condition) -> transition = ``assert_predicate`` (the property predicate).

    Returns ``(extra_widths, extra_transitions, ghost_by_latch_index)``.
    """
    vmap = parse_aiger_vmap(vmap_text)
    defs = parse_rtlil_latch_defs(rtlil_text)
    cond_names = _assert_condition_names(rtlil_text) if assert_predicate else set()
    ew, et, by_idx = {}, {}, {}
    for idx, (_kind, name) in vmap.items():
        if not name or "[" in name:
            continue  # named ISIR latch (Reg_... [bit]) -> handled normally
        g = f"{prefix}{idx}"
        if assert_predicate and name in cond_names:
            ew[g] = 1
            et[g] = assert_predicate
            by_idx[idx] = g
            continue
        d = defs.get(name)
        if not d or d not in widths:
            continue
        ew[g] = 1
        et[g] = f"(read {d})"
        by_idx[idx] = g
    return ew, et, by_idx


def extend_with_ghost_state(widths: dict, transitions: dict,
                            vmap_text: str, rtlil_text: str):
    """Return (widths2, transitions2, ghost_by_latch_index)."""
    ew, et, by_idx = ghost_state_for_latches(vmap_text, rtlil_text, widths)
    w2 = dict(widths); w2.update(ew)
    t2 = dict(transitions); t2.update(et)
    return w2, t2, by_idx


def ghost_candidates(pla_text: str, ghost_by_latch_index: dict,
                     negate_cube: bool = True) -> List[str]:
    """Clause predicates using ghost vars for latch indices with no name."""
    ilb, clauses = parse_pla(pla_text)
    idxs = []
    for nm in ilb:
        m = re.match(r"lo(\d+)$", nm)
        idxs.append(int(m.group(1)) if m else None)
    out = []
    for cube in clauses:
        lits = []
        for pos, ch in enumerate(cube):
            if ch == "-":
                continue
            k = idxs[pos] if pos < len(idxs) else None
            g = ghost_by_latch_index.get(k) if k is not None else None
            if g is None:
                lits = None
                break
            val = ch if not negate_cube else ("0" if ch == "1" else "1")
            lits.append(f"(eq (read {g}) {1 if val == '1' else 0})")
        if lits is None:
            continue
        if not lits:
            out.append("true")
            continue
        p = lits[0]
        for x in lits[1:]:
            p = f"(or {p} {x})"
        out.append(p)
    return out


def fold_and_pdr(aig_path, timeout: int = 120, abc: Optional[str] = None
                 ) -> Optional[str]:
    """Fold constraints ourselves (latch order preserved) then run ABC pdr.

    Returns the ``.pla`` invariant-dump text, whose ``.ilb lo<k>`` entries are
    the *original* latch indices (because we fold, not ABC).  This is the
    reliable route for translating PDR clauses to ISIR predicates.
    """
    import shutil
    import subprocess
    from pathlib import Path
    from isir.verification.sat_gate import aiger

    abc = abc or shutil.which("yosys-abc")
    if not abc:
        return None
    aig_path = Path(aig_path)
    net = aiger.parse(aig_path.read_bytes())
    folded = aiger.fold(net)
    folded_path = aig_path.with_name(aig_path.stem + "_folded.aig")
    folded_path.write_bytes(aiger.write(folded))
    try:
        subprocess.run(
            [abc, "-c", f'read_aiger "{folded_path}"; pdr -d -v -l'],
            capture_output=True, text=True, timeout=timeout)
    except Exception:
        return None
    pla = folded_path.with_name(folded_path.stem + "_inv.pla")
    return pla.read_text() if pla.exists() else None


def mine_ic3_candidates(rtl_path, top_module, spec_module,
                        timeout: int = 120) -> List[str]:
    """DEPRECATED: RTL-level ABC PDR mining (async2sync-polluted).

    Superseded by ``aig_backend.mine_isir_invariants``, which emits the clean
    ISIR-level sequential AIGER and mines ISIR-state lemmas directly (no
    async2sync clocked-assert latches).  Kept only for the parsing helpers it
    exercises; do not use for new candidate sources.
    """
    import warnings
    warnings.warn(
        "mine_ic3_candidates is deprecated; use "
        "isir.verification.sat_gate.aig_backend.mine_isir_invariants",
        DeprecationWarning, stacklevel=2)
    import tempfile
    from pathlib import Path
    from isir.verification.model_checker import _write_ic3_aiger
    from isir.cli.verify import _rtl_signal_map

    td = Path(tempfile.mkdtemp(prefix="isir_b7_"))
    aig = td / "design.aig"
    err = _write_ic3_aiger(Path(rtl_path), top_module, aig, timeout=timeout,
                           zinit=False)
    if err:
        return []
    aig_text = aig.read_bytes().decode("latin1")
    pla = fold_and_pdr(aig, timeout=timeout)
    if not pla:
        return []
    rtl_of_isir = _rtl_signal_map(spec_module)[0]
    return name_aware_candidates(aig_text, pla, rtl_of_isir)
