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
    functions_of, inline_functions, sexpr_to_string, uf_functions_of,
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
from isir.verification.sat_gate.gate_config import GateConfig


@dataclass
class GateResult:
    property: str
    base_status: str
    step_status: str
    evidence_action: Optional[EvidenceAction]
    reject_reason: Optional[str] = None
    certified: bool = False          # T3 DRAT refutation checked (CNF path)


def _to_status(s: str) -> Status:
    return {"sat": Status.SAT, "unsat": Status.UNSAT}.get(s, Status.UNKNOWN)


def _t3_certified(cnf) -> bool:
    """Independent T3 check: a CaDiCaL DRAT refutation accepted by the
    standalone DRAT checker (``certificate.verify_t3``)."""
    try:
        from isir.verification.sat_gate.solver_oneshot import solve_cnf_with_proof
        from isir.verification.sat_gate.certificate import verify_t3
        result, proof = solve_cnf_with_proof(cnf)
        if result.status != "unsat" or not proof:
            return False
        return bool(verify_t3(cnf.clauses, [], proof))
    except Exception:
        return False


def _dual_encoder_agrees(inv, init, transitions, widths) -> bool:
    """Dual-encoder agreement (T3): the independent word-level (SMT) encoder
    must also prove BASE_ENTAIL and IND_STEP, not just the bit-blast CNF."""
    try:
        from isir.verification.sat_gate.smt_encode import (
            solve_smt_base_entail, solve_smt_ind_step,
        )
        return (solve_smt_base_entail(init, inv, widths) == "unsat"
                and solve_smt_ind_step(inv, transitions, widths) == "unsat")
    except Exception:
        return False


def run_gate(spec_module, metrics: Optional[GateMetrics] = None,
             certify_t3: bool = False,
             config: Optional[GateConfig] = None,
             houdini_candidates: Optional[List[str]] = None
             ) -> Tuple[List[GateResult], GateMetrics]:
    """Run the gate over every `always` invariant of ``spec_module``.

    For each invariant: classify, compile BASE_ENTAIL + IND_STEP, solve
    one-shot, certify the UNSAT pair (T3) and map the result to an evidence
    action via the objective-free policy.  ``config`` (when given) only enables
    the gate / trips the kill switch; it never bypasses certification.
    """
    metrics = metrics or GateMetrics()
    if config is not None and not config.effective_enabled():
        return [], metrics
    widths = widths_of(spec_module)
    transitions = transitions_of(spec_module)
    memories = memories_of(spec_module)
    mem_transitions = memory_transitions_of(spec_module)
    init = initial_values(spec_module)
    functions = functions_of(spec_module)
    uf_functions = uf_functions_of(spec_module)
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
                    inv, transitions, mem_transitions, widths, memories,
                    functions=uf_functions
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
            # P0.2: a step-only result cannot justify a hard action: check the
            # initiation (BASE_ENTAIL) query over the same QF_ABV encoding.
            try:
                _mb_key = sat_cache_store.result_key(
                    {"init": sorted(init.items()), "inv": inv_str,
                     "w": sorted(widths.items()), "m": sorted(memories.items()),
                     "f": str(functions)})
                cached_mb = sat_cache_store.load_result("membase", _mb_key)
                if cached_mb is not None:
                    base_status = cached_mb
                    metrics.membase_reuse_count += 1
                else:
                    from isir.verification.mc_smt import _base_entail_memory
                    base_status = _base_entail_memory(
                        init, inv, widths, memories, functions=functions)
                    sat_cache_store.save_result("membase", _mb_key, base_status)
            except Exception:
                base_status = "unknown"
            # P0.1: the SMT result has no DRAT certificate -> no soundness-
            # critical action.  It stays a soft (FORWARD) hint.
            action = EvidenceAction.FORWARD
            metrics.hard_actions[action.value] = \
                metrics.hard_actions.get(action.value, 0) + 1
            results.append(GateResult(
                property=getattr(prop, "prop_name", "?"),
                base_status=base_status, step_status=step_status,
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
            # fall back to the SMT route (handles shifts, multiplication, etc.).
            _smt_key = sat_cache_store.result_key(
                {"inv": inv_str, "t": sorted(transitions.items()),
                 "w": sorted(widths.items()), "f": str(uf_functions)})
            cached_smt = sat_cache_store.load_result("smt", _smt_key)
            if cached_smt is not None:
                step_status = cached_smt
                metrics.smt_reuse_count += 1
            else:
                from isir.verification.sat_gate.smt_encode import solve_smt_ind_step
                try:
                    step_status = solve_smt_ind_step(inv, transitions, widths,
                                                     functions=uf_functions)
                except (ValueError, AssertionError) as e2:
                    metrics.record_unknown("compile")
                    results.append(GateResult(
                        property=getattr(prop, "prop_name", "?"),
                        base_status="unknown", step_status="unknown",
                        evidence_action=None, reject_reason=str(e2),
))
                    continue
                sat_cache_store.save_result("smt", _smt_key, step_status)
            metrics.record_call(step_status)
            # P0.1: SMT (arranged for array/arith predicates) carries no DRAT
            # certificate -> FORWARD until a certification path exists.
            action = EvidenceAction.FORWARD
            metrics.hard_actions[action.value] = \
                metrics.hard_actions.get(action.value, 0) + 1
            results.append(GateResult(
                property=getattr(prop, "prop_name", "?"),
                base_status="unknown", step_status=step_status,
                evidence_action=action,
))
            continue

        use_aig = config is not None and getattr(config, "aig_backend_enabled", False)
        if use_aig:
            from isir.verification.sat_gate.aig_backend import sat_via_aig
            base_status = sat_via_aig(base.to_aiger())
            step_status = sat_via_aig(step.to_aiger())
        else:
            base_status = solve_cnf(base.cnf).status
            step_status = solve_cnf(step.cnf).status
        metrics.record_call(step_status)

        # Map the pair to an evidence action (inductive pair is the T3 case).
        action = _disposition(base_status, step_status)
        certified = False
        cex_probe_on = (config is None
                        or getattr(config, "cex_probe_enabled", True))
        cex_source = None  # "base" | "cti" | None
        if action is EvidenceAction.PROVE_STEP:
            # P0.1: T3 — the CNF (which the bit-blast builds alongside the AIG)
            # encodes the same formula, so its independent DRAT refutations plus
            # the word-level SMT dual-encoder agreement certify the AIG verdict.
            # Reuse a previously-checked certificate for the same content.
            _cert_key = sat_cache_store.cert_key(inv_str, init, transitions,
                                                 widths)
            cached = sat_cache_store.load_cert(_cert_key)
            if cached is not None:
                certified = cached
                metrics.cert_reuse_count += 1
            else:
                certified = (_t3_certified(base.cnf) and _t3_certified(step.cnf)
                             and _dual_encoder_agrees(inv, init, transitions,
                                                      widths))
                sat_cache_store.save_cert(_cert_key, certified)
            if not certified:
                action = EvidenceAction.FORWARD
        elif action is EvidenceAction.REPORT_CEX:
            # base-entail counterexample from _disposition.
            if not cex_probe_on:
                action = EvidenceAction.FORWARD
            else:
                cex_source = "base"
        elif (action is EvidenceAction.FORWARD and base_status == "unsat"
              and step_status == "sat"
              and cex_probe_on
              and (config is None
                   or getattr(config, "cti_probe_enabled", True))):
            # Non-inductive: the CTI reachability probe decides a real
            # counterexample (REPORT_CEX, terminate) vs a spurious CTI (FORWARD
            # for strengthening).  A reachable CTI (whose composed replay checks)
            # is a sound counterexample; otherwise we stay conservative.
            # Reuse a previously-computed probe result for the same content.
            try:
                _cti_key = sat_cache_store.cti_key(inv_str, init, transitions,
                                                   widths, cti_probe_k=2)
                cached_cti = sat_cache_store.load_cti(_cti_key)
                if cached_cti is not None:
                    _reachable, _replay = cached_cti
                    metrics.cti_reuse_count += 1
                else:
                    from isir.verification.sat_gate.cti_probe import resolve_cti
                    _reachable, _replay = resolve_cti(init, transitions, widths,
                                                      inv, cti_probe_k=2)
                    sat_cache_store.save_cti(_cti_key, _reachable, _replay)
                if _reachable is True:
                    action = EvidenceAction.REPORT_CEX
                    cex_source = "cti"
            except Exception:  # noqa: BLE001
                pass  # conservative: keep FORWARD
        if action is not None:
            metrics.hard_actions[action.value] = \
                metrics.hard_actions.get(action.value, 0) + 1
        if cex_source == "base":
            metrics.cex_base_count += 1
        elif cex_source == "cti":
            metrics.cex_cti_count += 1

        results.append(GateResult(
            property=getattr(prop, "prop_name", "?"),
            base_status=base_status, step_status=step_status,
            evidence_action=action, certified=certified,
))

    if (houdini_candidates and config is not None
            and getattr(config, "houdini_assembler_enabled", False)
            and config.effective_enabled()):
        try:
            from isir.verification.sat_gate.houdini_assembler import (
                HoudiniMetrics,
            )
            if getattr(metrics, "houdini_metrics", None) is None:
                metrics.houdini_metrics = HoudiniMetrics()
            apply_houdini_to_rows(results, spec_module, houdini_candidates,
                                  config=config,
                                  metrics=metrics.houdini_metrics)
        except Exception:
            pass
    return results, metrics


def apply_houdini_to_rows(rows, spec_module, candidates,
                          config: Optional[GateConfig] = None,
                          metrics=None) -> int:
    """Opt-in Houdini hook: upgrade FORWARD/PARK rows via the assembler.

    Runs the assembler on the candidate list, requires the assembled
    conjunction to entail the property and to pass the T3 DRAT certification
    before the row's action becomes PROVE_STEP.  Returns the number upgraded.

    For ``classic_largest`` (target-independent) mode the assembler is run
    ONCE and the surviving conjunction is shared across all FORWARD rows; only
    the (cheap) per-target entailment check remains per-row.  For
    ``property_directed`` (target-dependent) mode it falls back to per-row.
    """
    import time
    from isir.verification.sat_gate.houdini_assembler import (
        run_houdini, entails, certify_conjunction, should_trigger_houdini,
        sanity_screen, positive_examples_from_spec,
    )

    widths = widths_of(spec_module)
    transitions = transitions_of(spec_module)
    init = initial_values(spec_module)
    max_rounds = getattr(config, "houdini_max_rounds", 16)
    budget = getattr(config, "houdini_solver_call_budget", 200)
    need_target = getattr(config, "houdini_target_entailment_required", True)
    mode = getattr(config, "houdini_mode", "classic_largest")
    screen = getattr(config, "houdini_positive_example_screen", True)
    # AIG-based Houdini is implied by AIG-based gating: when the gate routes
    # through AIG, the Houdini elimination/certification does too (no separate
    # toggle needed).  ``houdini_aig_enabled`` is retained only for backward
    # compatibility and is ignored here.
    use_aig = getattr(config, "aig_backend_enabled", False)

    # Collect the FORWARD/PARK rows and their targets once.
    fwd = []
    for r in rows:
        act = getattr(r.evidence_action, "value", r.evidence_action)
        if act not in ("forward", None):
            continue
        if not should_trigger_houdini(r.evidence_action, candidates):
            continue
        target = always_operand(spec_module, r.property)
        if target is None:
            continue
        fwd.append((r, target))
    if not fwd:
        return 0

    def _finalize(conj):
        """sanity-screen + certify once; returns the certified conjunction."""
        if screen:
            try:
                examples = positive_examples_from_spec(spec_module)
                sc = sanity_screen(conj, examples, widths)
                if sc == "FAIL":
                    if metrics is not None:
                        metrics.vacuity_rejects += 1
                    return None
            except Exception:
                pass
        cert = certify_conjunction(conj, transitions, widths, init, use_aig=use_aig)
        if metrics is not None:
            metrics.record_certified(bool(cert.get("certified")))
        return conj if cert.get("certified") else None

    if mode == "classic_largest":
        # target-independent: one assembler run shared across all rows
        t0 = time.time()
        res = run_houdini(candidates, transitions, widths, init,
                          max_rounds=max_rounds, solver_budget=budget,
                          mode=mode, use_aig=use_aig)
        if metrics is not None:
            metrics.record_run(res, time.time() - t0)
        if not res.inductive:
            return 0
        conj = _finalize(res.survivors_conjunction())
        if conj is None:
            return 0
        changed = 0
        for r, target in fwd:
            if need_target:
                ok = entails(conj, target, widths)
                if metrics is not None:
                    metrics.record_entailment(ok)
                if not ok:
                    continue
            r.evidence_action = EvidenceAction.PROVE_STEP
            r.certified = True
            changed += 1
        return changed

    # property_directed: target-dependent greedy minimization -> per-row
    changed = 0
    for r, target in fwd:
        res = run_houdini(candidates, transitions, widths, init,
                          max_rounds=max_rounds, solver_budget=budget,
                          mode=mode, target=target, use_aig=use_aig)
        if metrics is not None:
            metrics.record_run(res, 0.0)
        if not res.inductive:
            continue
        conj = _finalize(res.survivors_conjunction())
        if conj is None:
            continue
        if need_target:
            ok = entails(conj, target, widths)
            if metrics is not None:
                metrics.record_entailment(ok)
            if not ok:
                continue
        r.evidence_action = EvidenceAction.PROVE_STEP
        r.certified = True
        changed += 1
    return changed


def _disposition(base_status: str, step_status: str) -> Optional[EvidenceAction]:
    """Map the (base, step) solve pair to an evidence action."""
    if base_status == "unknown" or step_status == "unknown":
        return EvidenceAction.FORWARD
    if base_status == "sat":
        # the base case is violated -> a real counterexample (the init state
        # falsifies the invariant).  REPORT_CEX terminates the theorem branch.
        return EvidenceAction.REPORT_CEX
    # base UNSAT (holds)
    if step_status == "unsat":
        # the inductive pair holds -> T3 soundness-critical close.
        return EvidenceAction.PROVE_STEP
    # step SAT: a CTI -> forward for strengthening (never prune unsoundly).
    return EvidenceAction.FORWARD
