# src/isir/verification/sat_gate/memory_invariant_synth.py
#
# Memory-aware invariant-synthesis helpers.
#
# The Houdini candidate pool for memory-bearing designs needs a memory-aware
# consecution check: premise(s) /\ T(s,s') /\ not cand(s').  The always-kind
# SMT queries in smt_encode only check inv(s) /\ T /\ not inv(s'), which cannot
# isolate one candidate's consecution.  These primitives are shared by the
# synthesis routes (CTI CEGAR, abstraction PDR, grammar search).

from typing import Dict, Optional


def consecution_unsat(premise_pred: str, cand_pred: str,
                      transitions: Dict[str, str],
                      mem_transitions: Dict[str, str],
                      widths: Dict[str, int], memories,
                      functions=None, timeout: int = 300) -> bool:
    """Return True iff ``premise(s) /\ T(s,s') /\ not cand(s')`` is UNSAT."""
    from isir.verification.sat_gate import smt_encode as E

    decls, asserts, env, primed = E._always_common(
        transitions, mem_transitions, widths, memories, functions=functions)
    asserts.append(
        f"(assert {E._pred(premise_pred, widths, env, memories=memories, functions=functions)})")
    asserts.append(
        f"(assert (not {E._pred(cand_pred, widths, primed, memories=memories, functions=functions)}))")
    status = E._run_smt(
        decls + asserts,
        logic=("QF_AUFBV" if functions else "QF_ABV"),
        timeout=timeout)
    return status == "unsat"


def is_inductive(inv_pred: str, transitions: Dict[str, str],
                 mem_transitions: Dict[str, str], widths: Dict[str, int],
                 memories, functions=None, timeout: int = 300) -> bool:
    """Return True iff IND_STEP for ``inv_pred`` is UNSAT (``inv(s) /\ T /\ not inv(s')``)."""
    from isir.verification.sat_gate.smt_encode import (
        solve_smt_ind_step_with_memory,
    )
    return (solve_smt_ind_step_with_memory(
        inv_pred, transitions, mem_transitions, widths, memories,
        functions=functions) == "unsat")


def ind_step_model(inv_pred: str, transitions: Dict[str, str],
                   mem_transitions: Dict[str, str], widths: Dict[str, int],
                   memories, functions=None):
    """Return the memory IND_STEP model tuple (status, s, s', s_mem, s_prime_mem)."""
    from isir.verification.sat_gate.smt_encode import (
        solve_smt_ind_step_model_with_memory,
    )
    return solve_smt_ind_step_model_with_memory(
        inv_pred, transitions, mem_transitions, widths, memories,
        functions=functions)
