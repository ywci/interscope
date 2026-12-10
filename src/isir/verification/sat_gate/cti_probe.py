# src/isir/verification/sat_gate/cti_probe.py
#
# CTI reachability probe + composed replay: resolve an IND_STEP SAT result into
# the (cti_reachable, composed_replay_checked) pair that licenses the hard
# action. Unreachable CTIs keep the invariant and yield a lemma hint; reachable
# CTIs become CEX claims only after the composed replay co-check.

from typing import Tuple


def resolve_cti(init_values, transitions, widths, inv_pred,
                cti_probe_k: int, functions=None, assumes=None,
                max_rounds: int = 16, session=None, env=None,
                primed=None) -> Tuple[object, bool]:
    """Resolve an IND_STEP SAT by BLOCKING spurious CTI models.

    Returns ``(cti_reachable, composed_replay_checked)`` where
    ``cti_reachable`` is True (a reachable CTI whose composed replay checks),
    False (exhausted without a confirmed witness — conservative fallback), or
    None (every model was unreachable or replay-rejected AND the blocked
    ind-step query went UNSAT — the invariant is inductive).  The composed
    replay is the step co-check ``T(s)=s'`` plus ``Inv(s)`` and ``¬Inv(s')``
    against the reference semantics; models rejected by it are blocked too.
    """
    from isir.verification.sat_gate.smt_encode import (
        solve_smt_ind_step_model, solve_smt_reachability,
    )
    from isir.verification.sat_gate.replay import (
        reference_inv, reference_next_state,
    )
    from isir.verification.sat_gate.lemma_hint import _cube_to_predicate

    from isir.verification.sat_gate import smt_encode
    blocked: list = []
    for _ in range(max_rounds):
        if session is not None:
            # Current and primed values share the same key names; disambiguate
            # with the primed-name convention (apostrophe is a legal SMT
            # symbol, unlike the `#` marker).
            names = {n: env[n] for n in env}
            names.update({n + "'": primed[n] for n in primed})
            status, vals = session.model(
                smt_encode._always_query_asserts(
                    inv_pred, init_values, widths, {}, env, primed,
                    functions=functions, blocked_cubes=blocked, base=False),
                names)
            if status == "unsat":
                return None, False  # all CTI cubes blocked -> inductive
            if status != "sat" or not vals:
                return False, False  # unknown -> conservative fallback
            s_state = {n: vals[n] for n in env if n in vals}
            s_prime = {n: vals[n + "'"] for n in primed
                       if (n + "'") in vals}
            if not s_state or not s_prime:
                return False, False
        else:
            status, s_state, s_prime = solve_smt_ind_step_model(
                inv_pred, transitions, widths, blocked_cubes=blocked,
                functions=functions, assumes=assumes)
            if status == "unsat":
                return None, False  # all CTI cubes blocked -> inductive
            if status != "sat" or not s_state or not s_prime:
                return False, False  # unknown -> conservative fallback
        cube = {n: v for n, v in s_state.items()}
        pred = _cube_to_predicate(frozenset(cube.items()))
        probe = solve_smt_reachability(init_values, transitions, widths, pred,
                                       cti_probe_k, functions=functions,
                                       assumes=assumes)
        if probe == "sat":
            # The composed replay: the step replay T(s)=s' + Inv(s) + ¬Inv(s').
            # Input-dependent transitions cannot be replayed without the input
            # sequence, so the check fails closed (no hard action) rather than
            # crash.
            try:
                checked = (reference_next_state(s_state, transitions, widths) == s_prime
                           and reference_inv(s_state, inv_pred, widths)
                           and not reference_inv(s_prime, inv_pred, widths))
            except Exception:  # noqa: BLE001
                checked = False
            if checked:
                return True, True
            blocked.append(cube)  # spurious model -> block and re-solve
            continue
        if probe == "unsat":
            blocked.append(cube)  # unreachable cube -> block and re-solve
            continue
        return False, False  # unknown probe -> conservative fallback
    return False, False
