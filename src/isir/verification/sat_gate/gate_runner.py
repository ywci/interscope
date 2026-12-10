# src/isir/verification/sat_gate/gate_runner.py
#
# End-to-end gate runner: obligation -> policy -> compile -> solve -> certify
# -> disposition. This is the integration point the PERF path would call.

import logging
from dataclasses import dataclass
from typing import List, Optional, Tuple

logger = logging.getLogger(__name__)
from isir.verification.sat_gate.isir_bridge import (
    always_operand, initial_values, memories_of, memory_transitions_of,
    transitions_of, widths_of
)
from isir.verification.sat_gate.function_inliner import (
    functions_of, inline_functions, sexpr_to_string,
)
from isir.verification.sat_gate.compile_dyn import (
    compile_base_entail, compile_ind_step, compile_transitions, ind_step_from_t,
)
from isir.verification.sat_gate.coi import compute_support, slice_transitions
from isir.verification.sat_gate.bitblast import BitBlaster
from isir.verification.sat_gate import sat_cache_store
from isir.verification.sat_gate.solver_oneshot import solve_cnf
from isir.verification.sat_gate.smt_encode import solve_smt_ind_step_with_memory
from isir.verification.sat_gate.obligation import classify_predicate
from isir.verification.sat_gate.observe import GateMetrics
from isir.verification.sat_gate.policy import (
    CertState, CertTier, EvidenceAction, ModelApprox, QueryKind, Status,
    TargetScope, evidence_action
)


@dataclass
class GateResult:
    property: str
    base_status: str
    step_status: str
    evidence_action: Optional[EvidenceAction]
    reject_reason: Optional[str] = None


def _to_status(s: str) -> Status:
    return {"sat": Status.SAT, "unsat": Status.UNSAT}.get(s, Status.UNKNOWN)


def run_gate(spec_module, metrics: Optional[GateMetrics] = None,
             certify_t3: bool = False) -> Tuple[List[GateResult], GateMetrics]:
    """Run the gate over every `always` invariant of ``spec_module``.

    For each invariant: classify (fail-closed), compile BASE_ENTAIL + IND_STEP,
    solve one-shot, and map the (base, step) result to an evidence action via
    the objective-free policy.
    """
    metrics = metrics or GateMetrics()
    widths = widths_of(spec_module)
    transitions = transitions_of(spec_module)
    memories = memories_of(spec_module)
    mem_transitions = memory_transitions_of(spec_module)
    init = initial_values(spec_module)
    functions = functions_of(spec_module)
    # Incremental reuse via the cone of influence: inlining and the CNF
    # compilation of the transition relation are pure functions of the
    # property's COI slice, so they are computed once per slice instead of
    # once per property.
    transitions = {k: inline_functions(v, functions) for k, v in transitions.items()}
    mem_transitions = {k: inline_functions(v, functions) for k, v in mem_transitions.items()}
    _cnf_cache = {}
    _t_cache = {}
    results: List[GateResult] = []

    for prop in (getattr(spec_module, "property_ops", []) or []):
        expr = getattr(prop, "expression", None) or {}
        if expr.get("kind") != "always":
            continue
        inv = expr.get("operand")
        if not inv:
            continue
        metrics.eligible_pre += 1

        # inline functions ALWAYS: built-ins (min/max/clamp8/…) need no
        # user-defined function table.  The transition relation itself was
        # inlined once above.
        inv = inline_functions(inv, functions)
        inv_str = inv if isinstance(inv, str) else sexpr_to_string(inv)
        _support = compute_support(inv, transitions, memories)
        _sliced = slice_transitions(transitions, _support) if not memories else transitions

        reject = classify_predicate(inv_str)
        if reject:
            metrics.record_unknown(reject)
            results.append(GateResult(
                property=getattr(prop, "prop_name", "?"),
                base_status="unknown", step_status="unknown",
                evidence_action=None, reject_reason=reject,
))
            continue

        metrics.gateable += 1

        if memories:
            # Path B: memory-bearing design -> IND_STEP only via the SMT arrays.
            try:
                step_status = solve_smt_ind_step_with_memory(
                    inv, transitions, mem_transitions, widths, memories
)
            except (ValueError, AssertionError) as e:
                metrics.record_unknown("compile")
                results.append(GateResult(
                    property=getattr(prop, "prop_name", "?"),
                    base_status="unknown", step_status="unknown",
                    evidence_action=None, reject_reason=str(e),
))
                continue
            metrics.record_call(step_status)
            action = (EvidenceAction.PROVE_STEP if step_status == "unsat"
                      else EvidenceAction.FORWARD)
            if action is not None:
                metrics.hard_actions[action.value] = \
                    metrics.hard_actions.get(action.value, 0) + 1
            results.append(GateResult(
                property=getattr(prop, "prop_name", "?"),
                base_status="unknown", step_status=step_status,
                evidence_action=action,
))
            continue

        try:
            base = compile_base_entail(init, inv, widths)
            # Incremental reuse: the T-only fragment is a pure function of the
            # COI slice, so it is compiled once per slice; each property adds
            # its own Inv(s) ∧ ¬Inv(s') bits to a COPY of that fragment.  The
            # whole-formula cache (slice, operand) covers exact repeats.
            cache_key = (_support, inv_str) if not memories else None
            if cache_key is not None and cache_key in _cnf_cache:
                step = _cnf_cache[cache_key]
            elif not memories:
                t_key = _support
                if t_key in _t_cache:
                    t_blaster, primed_map = _t_cache[t_key]
                    step = ind_step_from_t(t_blaster.copy(), inv, widths, primed_map)
                else:
                    # Persistent reuse: the bit-blasted T fragment is a pure
                    # function of the slice; cold processes load it from the
                    # on-disk cache instead of recompiling.
                    fkey = sat_cache_store.fragment_key(_sliced, widths, "QF_ABV")
                    data = sat_cache_store.load_fragment(fkey)
                    if data is not None and isinstance(data, dict) \
                            and "blaster" in data and "primed_map" in data:
                        t_blaster = BitBlaster.deserialize(data["blaster"])
                        primed_map = data["primed_map"]
                        logger.info("Reused on-disk T fragment %s for slice %s",
                                    fkey, sorted(_support))
                    else:
                        t_blaster, primed_map = compile_transitions(_sliced, widths)
                        sat_cache_store.save_fragment(
                            fkey, {"blaster": t_blaster.serialize(),
                                   "primed_map": primed_map})
                    _t_cache[t_key] = (t_blaster, primed_map)
                    step = ind_step_from_t(t_blaster.copy(), inv, widths, primed_map)
                if cache_key is not None:
                    _cnf_cache[cache_key] = step
            else:
                step = compile_ind_step(inv, _sliced, widths)
        except (ValueError, AssertionError) as e:
            # fall back to the SMT route (handles shifts, multiplication, etc.)
            from isir.verification.sat_gate.smt_encode import solve_smt_ind_step
            try:
                step_status = solve_smt_ind_step(inv, transitions, widths)
            except (ValueError, AssertionError) as e2:
                metrics.record_unknown("compile")
                results.append(GateResult(
                    property=getattr(prop, "prop_name", "?"),
                    base_status="unknown", step_status="unknown",
                    evidence_action=None, reject_reason=str(e2),
))
                continue
            metrics.record_call(step_status)
            action = (EvidenceAction.PROVE_STEP if step_status == "unsat"
                      else EvidenceAction.FORWARD)
            if action is not None:
                metrics.hard_actions[action.value] = \
                    metrics.hard_actions.get(action.value, 0) + 1
            results.append(GateResult(
                property=getattr(prop, "prop_name", "?"),
                base_status="unknown", step_status=step_status,
                evidence_action=action,
))
            continue

        base_r = solve_cnf(base.cnf)
        step_r = solve_cnf(step.cnf)
        metrics.record_call(step_r.status)

        # Map the pair to an evidence action (inductive pair is the T3 case).
        action = _disposition(base_r.status, step_r.status)
        if action is not None:
            metrics.hard_actions[action.value] = \
                metrics.hard_actions.get(action.value, 0) + 1

        results.append(GateResult(
            property=getattr(prop, "prop_name", "?"),
            base_status=base_r.status, step_status=step_r.status,
            evidence_action=action,
))
    return results, metrics


def _disposition(base_status: str, step_status: str) -> Optional[EvidenceAction]:
    """Map the (base, step) solve pair to an evidence action."""
    if base_status == "unknown" or step_status == "unknown":
        return EvidenceAction.FORWARD
    if base_status == "sat":
        # the base case is violated -> a real counterexample candidate.
        return EvidenceAction.REJECT_CANDIDATE
    # base UNSAT (holds)
    if step_status == "unsat":
        # the inductive pair holds -> T3 soundness-critical close.
        return EvidenceAction.PROVE_STEP
    # step SAT: a CTI -> forward for strengthening (never prune unsoundly).
    return EvidenceAction.FORWARD
