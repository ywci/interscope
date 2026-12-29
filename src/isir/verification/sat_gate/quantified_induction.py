# src/isir/verification/sat_gate/quantified_induction.py
#
# Quantifier-free ∀-induction for check-input memory properties.
#
# The QF-ABV free-variable induction step (`smt_encode.solve_smt_ind_step_with_memory`)
# treats a property's "check inputs" (inputs that appear in the property but not
# the transition) as a *shared* free variable between pre- and post-state.  That
# check is sound but INCOMPLETE: for ``∀ chk. P(chk)`` it can return SAT
# ("non-inductive") when the property is actually inductive under the correct ``∀`` semantics.
#
# The correct step is
#
#     (∀ chk. P(s, chk) ∧ ⋀ S(s, chk)) ∧ T(s,s')  →  (∀ chk. P(s', chk)).
#
# This module checks it QUANTIFIER-FREE by finite instantiation: Skolemize the
# conclusion's check inputs, then instantiate the antecedent's ∀-predicates at the
# transition's *written* indices plus the Skolem constants.  The transition is a
# store-chain writing few indices, so that set suffices, and instantiations-UNSAT
# implies full-∀-UNSAT (sound).
#
# Check inputs are classified by address width into *line* (16-bit, indexing the
# ``d*`` arrays) and *holder* (5-bit, indexing ``h*``); each predicate's free
# inputs are instantiated over the cartesian product of their per-width domains.

from __future__ import annotations

import itertools
import re
import subprocess
import tempfile
from pathlib import Path
from typing import Dict, List, Sequence, Tuple
from isir.verification.sat_gate import smt_encode as E
from isir.utils.rule_order import ordered_rules


def _run_z3(lines: Sequence[str], timeout: int = 180) -> str:
    body = "\n".join(list(lines) + ["(check-sat)"]) + "\n"
    with tempfile.NamedTemporaryFile("w", suffix=".smt2", delete=False) as fh:
        fh.write(body)
        path = fh.name
    try:
        p = subprocess.run(["z3", path], capture_output=True, text=True, timeout=timeout)
        out = p.stdout.strip()
        return out.splitlines()[0] if out else p.stderr[:200]
    finally:
        Path(path).unlink()


def collect_write_terms(spec) -> Tuple[List[str], List[str]]:
    """Return (line_terms, holder_terms): `mem_write` indices by address width."""
    line, holder = [], []
    from isir.verification.sat_gate.isir_bridge import memories_of
    mm = memories_of(spec)
    for rule in ordered_rules(spec):
        for action in getattr(rule, "actions", []) or []:
            m = re.match(r"\(mem_write\s+(\w+)\s+(.+?)\s+(.+)\)\s*$", action.strip())
            if not m:
                continue
            mem, idx = m.group(1), m.group(2)
            (holder if mm[mem][1] <= 5 else line).append(idx)
    return line, holder


def _free_inputs(pred, inputs: Sequence[str]) -> List[str]:
    s = pred if isinstance(pred, str) else " ".join(map(str, pred))
    return [n for n in inputs if re.search(rf"\b{re.escape(n)}\b", s)]


def _width_domains(widths, memories, prop_check_inputs, line_terms, holder_terms):
    """Instantiation domains keyed by exact SMT width.

    A check input may only be instantiated with terms of the SAME width —
    substituting a 14-bit term for a 10-bit check input is a z3 sort error.
    Group the Skolems and the written indices by their exact width.
    """
    sk = {c: f"sk_{c}" for c in prop_check_inputs}
    by_width: Dict[int, List[str]] = {}
    for c in prop_check_inputs:
        by_width.setdefault(widths[c], []).append(sk[c])
    for _t in list(line_terms) + list(holder_terms):
        try:
            _w = E._term_width(_t, widths, memories=memories)
        except Exception:
            _w = None
        if _w is not None and _t not in by_width.get(_w, []):
            by_width.setdefault(_w, []).append(_t)
    return sk, by_width


def check_quantified_step(spec, prop_expr, strengthening: Sequence,
                          check_inputs: Sequence[str],
                          prop_check_inputs: Sequence[str],
                          extra_widths: dict = None) -> str:
    """Check the ∀-quantified induction step for one property.

    ``check_inputs``: every check input used by the property *or* its
    strengthening lemmas.  ``prop_check_inputs``: the property's own check
    inputs (Skolemized in the conclusion).
    """
    from isir.verification.sat_gate.isir_bridge import (
        memories_of, memory_transitions_of, transitions_of, widths_of,
    )
    widths = dict(widths_of(spec))
    if extra_widths:
        widths.update(extra_widths)
    memories = memories_of(spec)
    mem_transitions = {k: v for k, v in memory_transitions_of(spec).items()}
    for m in memories:
        mem_transitions.setdefault(m, ["read", m])
    line_terms, holder_terms = collect_write_terms(spec)

    env: Dict[str, str] = {}
    decls = E._declare(env, widths, memories)
    for mem, (ew, aw) in memories.items():
        decls.append(f"(declare-const {mem}p (Array (_ BitVec {aw}) (_ BitVec {ew})))")
        env[mem + "p"] = mem + "p"

    asserts: List[str] = []
    base_env = {n: n for n in widths}
    base_env.update({m: m for m in memories})
    for mem, ex in mem_transitions.items():
        asserts.append(f"(assert (= {mem}p {E._term(ex, widths, base_env, memories=memories)}))")

    # Skolem constants for the property's check inputs (conclusion)
    sk = {c: f"sk_{c}" for c in prop_check_inputs}
    for c in prop_check_inputs:
        decls.append(f"(declare-const sk_{c} (_ BitVec {widths[c]}))")
        widths[f"sk_{c}"] = widths[c]

    # per-width instantiation domains: skolems and written indices grouped by
    # exact SMT width (a check input may only take terms of its own width).
    sk, by_width = _width_domains(widths, memories, prop_check_inputs,
                                  line_terms, holder_terms)

    for pred in (prop_expr, *strengthening):
        free = _free_inputs(pred, check_inputs)
        domains = [by_width.get(widths[c], []) for c in free]
        for combo in itertools.product(*domains):
            sub = dict(env)
            for c, t in zip(free, combo):
                sub[c] = t
            asserts.append(f"(assert {E._pred(pred, widths, sub, memories=memories)})")

    # conclusion negated: not property(post, skolem)
    post_env = {m: m + "p" for m in memories}
    post_env.update({n: n for n in widths})
    for c in prop_check_inputs:
        post_env[c] = sk[c]
    asserts.append(f"(assert (not {E._pred(prop_expr, widths, post_env, memories=memories)}))")

    return _run_z3(decls + asserts)


def prove_inductive(spec, prop_expr, strengthening: Sequence,
                    check_inputs: Sequence[str],
                    prop_check_inputs: Sequence[str],
                    extra_widths: dict = None) -> Tuple[str, str]:
    """Return (base, step) SMT verdicts; ``('unsat','unsat')`` = inductive."""
    from isir.verification.sat_gate.isir_bridge import memories_of, widths_of
    widths = dict(widths_of(spec))
    if extra_widths:
        widths.update(extra_widths)
    memories = memories_of(spec)

    env: Dict[str, str] = {}
    decls = E._declare(env, widths, memories)
    asserts = []
    for mem, (ew, aw) in memories.items():
        asserts.append(f"(assert (= {env[mem]} ((as const (Array (_ BitVec {aw})"
                       f" (_ BitVec {ew}))) (_ bv0 {ew}))))")
    for c in prop_check_inputs:
        decls.append(f"(declare-const sk_{c} (_ BitVec {widths[c]}))")
        env[c] = f"sk_{c}"
        widths[f"sk_{c}"] = widths[c]
    asserts.append(f"(assert (not {E._pred(prop_expr, widths, env, memories=memories)}))")
    base = _run_z3(decls + asserts)

    step = check_quantified_step(spec, prop_expr, strengthening,
                                 check_inputs, prop_check_inputs, extra_widths)
    return base, step


def _inputs_in(terms, widths) -> "set[str]":
    """Input names referenced (as whole tokens) in the given S-expression terms."""
    used: set = set()
    for t in terms:
        s = t if isinstance(t, str) else " ".join(map(str, t))
        for n in widths:
            if re.search(rf"\b{re.escape(n)}\b", s):
                used.add(n)
    return used


def prove_spec_property(spec, prop_name, strengthening_names=None,
                        extra_widths=None):
    """Prove a check-input `always` property via quantified forall-induction.

    Auto-identifies the property's check inputs (inputs used by the property or
    its strengthening but not by the transition), collects the strengthening
    (by default every *other* `always` property), and runs :func:`prove_inductive`.
    Returns ``(base, step)`` or ``None`` when the property has no check inputs.
    """
    from isir.verification.sat_gate.isir_bridge import (
        always_operand, memories_of, memory_transitions_of, transitions_of,
        widths_of,
    )
    from isir.verification.sat_gate.function_inliner import functions_of, inline_functions

    inv = always_operand(spec, prop_name)
    if inv is None:
        return None
    f = functions_of(spec)
    widths = widths_of(spec)
    memories = memories_of(spec)
    tr = {k: inline_functions(v, f) for k, v in transitions_of(spec).items()}
    mt = {k: inline_functions(v, f) for k, v in memory_transitions_of(spec).items()}
    inv = inline_functions(inv, f)

    if strengthening_names is None:
        strengthening_names = [
            p.prop_name for p in getattr(spec, "property_ops", []) or []
            if p.prop_name != prop_name and always_operand(spec, p.prop_name) is not None
        ]
    strengthening = [inline_functions(always_operand(spec, n), f)
                     for n in strengthening_names]

    # Ownership candidates: drop-conjunct weakenings (e.g. IWEAK) plus the
    # exists-dual (V1), generated from the property itself.
    from isir.verification.sat_gate.template_candidates import (
        ownership_exists_dual_candidates, strengthening_candidates,
    )
    for _c in (strengthening_candidates(inv, memories)
               + ownership_exists_dual_candidates(inv, memories, widths)):
        strengthening.append(_c)

    trans_used = _inputs_in(list(tr.values()) + list(mt.values()), widths)
    prop_used = _inputs_in([inv], widths)
    strength_used = _inputs_in(strengthening, widths)

    check_inputs = sorted((prop_used | strength_used) - trans_used)
    prop_check_inputs = sorted(prop_used - trans_used)
    if not prop_check_inputs:
        return None
    return prove_inductive(spec, inv, strengthening, check_inputs,
                           prop_check_inputs, extra_widths)


def _substitute(sexpr, mapping):
    """Replace bare atoms in an S-expression (atom-for-atom substitution)."""
    from isir.utils.expr import parse_sexpr
    if isinstance(sexpr, str):
        try:
            p = parse_sexpr(sexpr)
            if isinstance(p, list):
                return _substitute(p, mapping)
        except Exception:  # noqa: BLE001
            pass
        return mapping.get(sexpr, sexpr)
    if isinstance(sexpr, list):
        return [_substitute(x, mapping) for x in sexpr]
    return sexpr


def certify_property(spec, prop_name):
    """T3/DRAT-certify a check-input property via quantified-induction.

    Builds the instantiated strengthened invariant (property + the other
    always-properties + auto-synthesized ownership/weakening lemmas), the
    hierarchical symbolic-index system (small memories CNF + big memories
    symbolic-index), and runs the T3 + dual-encoder certification.

    Returns ``(certified, base_status, step_status)``, or ``None`` when the
    property has no check inputs or the system cannot be built.
    """
    import itertools

    from isir.verification.sat_gate.isir_bridge import (
        always_operand, memories_of, memory_transitions_of, transitions_of,
        widths_of,
    )
    from isir.verification.sat_gate.function_inliner import (
        functions_of, inline_functions,
    )
    from isir.verification.sat_gate.symbolic_index import build_hierarchical_system
    from isir.verification.sat_gate.memory_cnf import small_memories
    from isir.verification.sat_gate.gate_runner import _certify_symbolic_system

    inv = always_operand(spec, prop_name)
    if inv is None:
        return None
    f = functions_of(spec)
    widths = widths_of(spec)
    memories = memories_of(spec)
    tr = {k: inline_functions(v, f) for k, v in transitions_of(spec).items()}
    mt = {k: inline_functions(v, f) for k, v in memory_transitions_of(spec).items()}
    inv = inline_functions(inv, f)

    strengthening = [inline_functions(always_operand(spec, n), f) for n in (
        [p.prop_name for p in getattr(spec, "property_ops", []) or []
         if p.prop_name != prop_name and always_operand(spec, p.prop_name) is not None])]
    from isir.verification.sat_gate.template_candidates import (
        ownership_exists_dual_candidates, strengthening_candidates,
    )
    for _c in (strengthening_candidates(inv, memories)
               + ownership_exists_dual_candidates(inv, memories, widths)):
        strengthening.append(_c)

    trans_used = _inputs_in(list(tr.values()) + list(mt.values()), widths)
    prop_used = _inputs_in([inv], widths)
    strength_used = _inputs_in(strengthening, widths)
    check_inputs = sorted((prop_used | strength_used) - trans_used)
    prop_check_inputs = sorted(prop_used - trans_used)
    if not prop_check_inputs:
        return None

    # Houdini-eliminate the strengthening to a minimal SMT-inductive set: the
    # hierarchical T3 cert is the expensive step, and extra (holder-domain)
    # lemmas can make the abstraction non-inductive even though the concrete is.
    minimal = list(strengthening)
    for i in range(len(minimal) - 1, -1, -1):
        reduced = minimal[:i] + minimal[i + 1:]
        b, st = prove_inductive(spec, inv, reduced, check_inputs,
                                prop_check_inputs)
        if b == "unsat" and st == "unsat":
            minimal = reduced
    strengthening = minimal

    widths = dict(widths)
    for c in prop_check_inputs:
        widths[f"sk_{c}"] = widths[c]

    line_terms, holder_terms = collect_write_terms(spec)
    sk, by_width = _width_domains(widths, memories, prop_check_inputs,
                                  line_terms, holder_terms)
    conjuncts = []
    for pred in (inv, *strengthening):
        free = _free_inputs(pred, check_inputs)
        domains = [by_width.get(widths[c], []) for c in free]
        for combo in itertools.product(*domains):
            conjuncts.append(_substitute(pred, {c: t for c, t in zip(free, combo)}))
    inv_sexpr = ["and"] + conjuncts

    mt_full = dict(mt)
    for m in memories:
        mt_full.setdefault(m, ["read", m])
    small = small_memories(memories, 1024)
    sx = build_hierarchical_system(inv_sexpr, tr, mt_full, widths, memories,
                                   small, max_terms=200)
    if sx is None:
        return None
    certified, _reused = _certify_symbolic_system(sx)
    if certified:
        return True, "unsat", "unsat"
    return False, None, None
