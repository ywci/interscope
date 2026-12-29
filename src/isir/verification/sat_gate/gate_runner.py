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
    cti_blocking_proved: bool = False  # SMT MC CTI-blocking route "proved"
    smt_inductive: bool = False        # SMT memory path: base+step unsat, no T3 cert
    smt_strengthening: Optional[str] = None  # weakening used for smt_inductive
    symbolic_index_certified: bool = False    # T3 on the representative-cell abstraction
    hierarchical_memory_certified: bool = False  # T3 on small-mem CNF + symbolic-index composition


def _to_status(s: str) -> Status:
    return {"sat": Status.SAT, "unsat": Status.UNSAT}.get(s, Status.UNKNOWN)


def _t3_certified(cnf, clause_limit=None) -> bool:
    """Independent T3 check: a CaDiCaL DRAT refutation accepted by the
    standalone DRAT checker (``certificate.verify_t3``).

    ``clause_limit`` (GateConfig.cadical195_clause_limit) selects the proof
    solver: Cadical195 below it, Cadical103 above.
    """
    try:
        from isir.verification.sat_gate.solver_oneshot import solve_cnf_with_proof
        from isir.verification.sat_gate.certificate import verify_t3
        result, proof = solve_cnf_with_proof(cnf, clause_limit=clause_limit)
        if result.status != "unsat" or not proof:
            return False
        try:
            from isir.verification.sat_gate.drat_trim import verify_drat_trim
            verdict = verify_drat_trim(cnf.clauses, [], proof)
            if verdict is not None:
                return bool(verdict)
        except Exception:  # noqa: BLE001
            pass
        return bool(verify_t3(cnf.clauses, [], proof))
    except Exception:
        return False


def _certify_symbolic_system(sx, clause_limit=None):
    """T3 + dual-encoder certification for an abstract (symbolic-index or
    hierarchical) system, with the persistent cert cache.

    Returns ``(certified, cache_reused)``.
    """
    from isir.verification.sat_gate.compile_dyn import (
        compile_ind_step as _sx_ind, compile_base_entail as _sx_base,
    )
    from isir.verification.sat_gate.smt_encode import (
        solve_smt_ind_step as _sx_smt_ind,
        solve_smt_base_entail as _sx_smt_base,
    )
    _key = sat_cache_store.cert_key(
        sexpr_to_string(sx["inv"]), sx["init"],
        sx["transitions"], sx["widths"])
    _hit = sat_cache_store.load_cert(_key)
    if _hit is True:
        return True, True
    if _hit is not None:
        return False, False
    _b = _sx_base(sx["init"], sx["inv"], sx["widths"])
    _s = _sx_ind(sx["inv"], sx["transitions"], sx["widths"])
    ok = bool(_t3_certified(_b.cnf, clause_limit)
              and _t3_certified(_s.cnf, clause_limit)
              and _sx_smt_ind(sx["inv"], sx["transitions"],
                              sx["widths"]) == "unsat"
              and _sx_smt_base(sx["init"], sx["inv"],
                               sx["widths"]) == "unsat")
    sat_cache_store.save_cert(_key, ok)
    return ok, False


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


def _dual_encoder_agrees_memory(inv, init, transitions, mem_transitions,
                                widths, memories, functions=None) -> bool:
    """Memory-aware dual-encoder agreement for the CNF memory bit-blast."""
    try:
        from isir.verification.sat_gate.smt_encode import (
            solve_smt_ind_step_with_memory,
        )
        from isir.verification.mc_smt import _base_entail_memory
        return (solve_smt_ind_step_with_memory(
                    inv, transitions, mem_transitions, widths, memories,
                    functions=functions) == "unsat"
                and _base_entail_memory(
                    init, inv, widths, memories,
                    functions=functions) == "unsat")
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
    # Use the dataclass defaults when no config is passed (e.g. the CLI's
    # --sat-gate), so the defaults (hierarchical CNF, Houdini assembler) apply
    # instead of the stale getattr fallbacks below.
    config = config or GateConfig()
    if not config.effective_enabled():
        return [], metrics
    _mem_max = getattr(config, "memory_cnf_max_bits", 1024)
    _ring_max = getattr(config, "ring_buffer_max_bits", 256)
    _sx_max_terms = getattr(config, "symbolic_index_max_terms", 24)
    _c195_limit = getattr(config, "cadical195_clause_limit", 600_000)
    _c195_limit_hier = getattr(config, "cadical195_hierarchical_clause_limit",
                               _c195_limit)
    _hier_enabled = bool(getattr(config, "hierarchical_memory_cnf_enabled", False))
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
    # inline_functions returns S-expressions (lists), so test the string form.
    _any_mem_read = any(
        "mem_read" in (v if isinstance(v, str) else sexpr_to_string(v))
        for v in transitions.values())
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
        _mem_touched = bool(memories) and (
            "mem_read" in inv_str or "mem_write" in inv_str
            or any(m in _support for m in memories)
            or _any_mem_read)
        _sliced = (transitions if _mem_touched
                   else slice_transitions(transitions, _support))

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

        if _mem_touched:
            try:
                from isir.verification.sat_gate.memory_cnf import (
                    memory_bits, build as _build_mem_cnf, rewrite_mem_reads,
                )
                from isir.verification.sat_gate.memory_cnf import (
                    memory_support,
                )
                _msup = memory_support(inv, transitions, mem_transitions)
                _mtr = {k: v for k, v in transitions.items() if k in _msup}
                _mmt = {k: v for k, v in mem_transitions.items() if k in _msup}
                _mmem = {k: v for k, v in memories.items() if k in _msup}
                if memory_bits(_mmem) <= _mem_max:
                    _ext_tr, _ext_w, _cells = _build_mem_cnf(
                        _mtr, _mmt, _mmem, widths)
                    _inv_rw = rewrite_mem_reads(inv, _cells)
                    _init_ext = dict(init)
                    _init_ext.update(
                        {cn: 0 for cs in _cells.values() for cn in cs})
                    _base = compile_base_entail(_init_ext, _inv_rw, _ext_w)
                    _step = compile_ind_step(_inv_rw, _ext_tr, _ext_w)
                    _b = solve_cnf(_base.cnf).status
                    _s2 = solve_cnf(_step.cnf).status
                    metrics.record_call(_s2)
                    if _b == "unsat" and _s2 == "unsat":
                        _mkey = sat_cache_store.result_key({
                            "inv": inv_str,
                            "init": sorted(init.items()),
                            "t": sorted(transitions.items()),
                            "w": sorted(widths.items()),
                            "m": sorted(memories.items()),
                            "mt": sorted(mem_transitions.items()),
                            "kind": "memcnf-t3",
                        })
                        _mhit = sat_cache_store.load_cert(_mkey)
                        if _mhit is True:
                            _cert = True
                            metrics.cert_reuse_count += 1
                        elif _mhit is None:
                            _cert = (_t3_certified(_base.cnf, _c195_limit)
                                     and _t3_certified(_step.cnf, _c195_limit)
                                     and _dual_encoder_agrees_memory(
                                         inv, init, _mtr, _mmt,
                                         widths, _mmem, functions=uf_functions))
                            sat_cache_store.save_cert(_mkey, _cert)
                        else:
                            _cert = False
                        if _cert:
                            action = EvidenceAction.PROVE_STEP
                            metrics.hard_actions[action.value] = (
                                metrics.hard_actions.get(action.value, 0) + 1)
                            results.append(GateResult(
                                property=getattr(prop, "prop_name", "?"),
                                base_status=_b, step_status=_s2,
                                evidence_action=action, certified=True,
                            ))
                            continue
            except Exception:  # noqa: BLE001
                pass

            _ring_done = False
            try:
                from isir.utils.expr import parse_sexpr as _parse_sexpr
                from isir.verification.sat_gate.template_candidates import (
                    ring_buffer_candidates,
                )
                from isir.verification.sat_gate.memory_cnf import (
                    memory_bits, build as _build_mem_cnf, rewrite_mem_reads,
                    memory_support,
                )
                _rsup = memory_support(inv, transitions, mem_transitions)
                _rtr = {k: v for k, v in transitions.items() if k in _rsup}
                _rmt = {k: v for k, v in mem_transitions.items() if k in _rsup}
                _rmem = {k: v for k, v in memories.items() if k in _rsup}
                if memory_bits(_rmem) <= _ring_max:
                    _rext_tr, _rext_w, _rcells = _build_mem_cnf(
                        _rtr, _rmt, _rmem, widths)
                    _rinit = dict(init)
                    _rinit.update(
                        {cn: 0 for cs in _rcells.values() for cn in cs})
                    _inv_s = inv if isinstance(inv, str) else sexpr_to_string(inv)
                    for _cand in ring_buffer_candidates(
                            inv, transitions, widths, memories):
                        _cstr = f"(and {_inv_s} {_cand})"
                        _crw = rewrite_mem_reads(_parse_sexpr(_cstr), _rcells)
                        _base_c = compile_base_entail(_rinit, _crw, _rext_w)
                        _step_c = compile_ind_step(_crw, _rext_tr, _rext_w)
                        _bc = solve_cnf(_base_c.cnf).status
                        _sc = solve_cnf(_step_c.cnf).status
                        if _bc == "unsat" and _sc == "unsat":
                            if (_t3_certified(_base_c.cnf, _c195_limit)
                                    and _t3_certified(_step_c.cnf, _c195_limit)
                                    and _dual_encoder_agrees_memory(
                                        _cstr, init, _rtr, _rmt,
                                        widths, _rmem, functions=uf_functions)):
                                action = EvidenceAction.PROVE_STEP
                                metrics.hard_actions[action.value] = (
                                    metrics.hard_actions.get(action.value, 0) + 1)
                                results.append(GateResult(
                                    property=getattr(prop, "prop_name", "?"),
                                    base_status=_bc, step_status=_sc,
                                    evidence_action=action, certified=True,
                                ))
                                _ring_done = True
                                break
            except Exception:  # noqa: BLE001
                pass
            if _ring_done:
                continue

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
            _cti_blocking = False
            _smt_inductive = (step_status == "unsat" and base_status == "unsat")
            _smt_strengthening = None
            if step_status == "sat" and memories:
                try:
                    from isir.verification.sat_gate.template_candidates import (
                        strengthening_candidates,
                    )
                    from isir.verification.mc_smt import _base_entail_memory
                    _inv_s = inv if isinstance(inv, str) else sexpr_to_string(inv)
                    for _cand in strengthening_candidates(inv, memories):
                        _conj = f"(and {_inv_s} {_cand})"
                        if (solve_smt_ind_step_with_memory(
                                _conj, transitions, mem_transitions, widths,
                                memories, functions=uf_functions) == "unsat"
                                and _base_entail_memory(
                                    init, _conj, widths, memories,
                                    functions=uf_functions) == "unsat"):
                            _smt_inductive = True
                            _smt_strengthening = _cand
                            break
                except Exception:  # noqa: BLE001
                    pass
            _sx_certified = False
            _hier_certified = False
            if step_status == "sat" and memories and not _smt_inductive:
                try:
                    from isir.verification.mc_smt import run_smt_mc
                    _mc = run_smt_mc(spec_module, getattr(prop, "prop_name", "?"))
                    if _mc and _mc.get("status") == "proved":
                        _cti_blocking = True
                        # T3/DRAT-certify the quantified-induction proof.
                        try:
                            from isir.verification.sat_gate.quantified_induction import (
                                certify_property,
                            )
                            _cert = certify_property(
                                spec_module, getattr(prop, "prop_name", "?"))
                            if _cert and _cert[0]:
                                _sx_certified = True
                                _hier_certified = True
                        except Exception:  # noqa: BLE001
                            pass
                except Exception:  # noqa: BLE001
                    pass
            if _smt_inductive and memories:
                try:
                    from isir.utils.expr import parse_sexpr as _psx
                    from isir.verification.sat_gate.symbolic_index import (
                        build_symbolic_index_system,
                    )
                    _sx_inv = inv
                    if _smt_strengthening:
                        _sx_inv = ["and", inv, _psx(_smt_strengthening)]
                    _sx = build_symbolic_index_system(
                        _sx_inv, transitions, mem_transitions, widths,
                        memories, max_terms=_sx_max_terms)
                    if _sx is not None:
                        _sx_certified, _reused = _certify_symbolic_system(
                            _sx, _c195_limit)
                        if _reused:
                            metrics.cert_reuse_count += 1
                    if not _sx_certified and _hier_enabled:
                        from isir.verification.sat_gate.symbolic_index import (
                            build_hierarchical_system,
                        )
                        from isir.verification.sat_gate.memory_cnf import (
                            small_memories as _small_mems,
                        )
                        _small = _small_mems(memories, _mem_max)
                        if _small and len(_small) < len(memories):
                            _hx = build_hierarchical_system(
                                _sx_inv, transitions, mem_transitions, widths,
                                memories, _small, max_terms=_sx_max_terms)
                            if _hx is not None:
                                _hx_ok, _hx_reused = _certify_symbolic_system(
                                    _hx, _c195_limit_hier)
                                if _hx_reused:
                                    metrics.cert_reuse_count += 1
                                if _hx_ok:
                                    _sx_certified = True
                                    _hier_certified = True
                except Exception:  # noqa: BLE001
                    pass
            if _sx_certified:
                action = EvidenceAction.PROVE_STEP
                metrics.hard_actions[action.value] = (
                    metrics.hard_actions.get(action.value, 0) + 1)
                results.append(GateResult(
                    property=getattr(prop, "prop_name", "?"),
                    base_status=base_status, step_status=step_status,
                    evidence_action=action, certified=True,
                    smt_inductive=_smt_inductive,
                    smt_strengthening=_smt_strengthening,
                    symbolic_index_certified=True,
                    hierarchical_memory_certified=_hier_certified,
                ))
                continue
            metrics.hard_actions[action.value] = \
                metrics.hard_actions.get(action.value, 0) + 1
            results.append(GateResult(
                property=getattr(prop, "prop_name", "?"),
                base_status=base_status, step_status=step_status,
                evidence_action=action,
                cti_blocking_proved=_cti_blocking,
                smt_inductive=_smt_inductive,
                smt_strengthening=_smt_strengthening,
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
                certified = (_t3_certified(base.cnf, _c195_limit) and _t3_certified(step.cnf, _c195_limit)
                             and _dual_encoder_agrees(inv, init, _sliced,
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

    if (config is not None
            and getattr(config, "houdini_assembler_enabled", False)
            and config.effective_enabled()):
        try:
            from isir.verification.sat_gate.houdini_assembler import (
                HoudiniMetrics,
            )
            if getattr(metrics, "houdini_metrics", None) is None:
                metrics.houdini_metrics = HoudiniMetrics()
            apply_houdini_to_rows(results, spec_module,
                                  houdini_candidates or [],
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
    import json
    import time
    from isir.verification.sat_gate.houdini_assembler import (
        run_houdini, entails, certify_conjunction, should_trigger_houdini,
        sanity_screen, positive_examples_from_spec, HoudiniResult,
    )

    widths = widths_of(spec_module)
    transitions = transitions_of(spec_module)
    init = initial_values(spec_module)
    if not transitions:
        return 0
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
    use_cores = getattr(config, "houdini_use_cores", True)

    def _bounded_cex(target):
        try:
            _bk = sat_cache_store.result_key({
                "kind": "houdini-bounded-cex", "target": target,
                "t": sorted(transitions.items()),
                "w": sorted(widths.items()),
                "i": sorted(init.items()), "d": 6,
            })
            _bc = sat_cache_store.load_result("houbcex", _bk)
            if _bc is not None:
                return _bc == "bounded_cex"
            from isir.verification.sat_gate.bounded_fallback import bounded_fallback
            _br = bounded_fallback(init, transitions, widths,
                                   f"(not {target})",
                                   max_depth=6)
            sat_cache_store.save_result("houbcex", _bk, _br)
            return _br == "bounded_cex"
        except Exception:  # noqa: BLE001
            return False

    def _run_houdini_cached(pool, target=None):
        # If run_houdini is monkeypatched (tests), bypass the cache so the
        # patched callable is actually exercised.
        _hooked = getattr(run_houdini, "__module__", "") != (
            "isir.verification.sat_gate.houdini_assembler")
        if _hooked:
            return run_houdini(pool, transitions, widths, init,
                               max_rounds=max_rounds, solver_budget=budget,
                               mode=mode, target=target, use_aig=use_aig,
                               use_cores=use_cores)
        try:
            _hk = sat_cache_store.result_key({
                "kind": "houdini-run", "cands": list(pool),
                "t": sorted(transitions.items()),
                "w": sorted(widths.items()),
                "i": sorted(init.items()),
                "mode": mode, "target": target or "",
                "rounds": max_rounds, "budget": budget,
                "aig": bool(use_aig), "cores": bool(use_cores),
            })
            _hc = sat_cache_store.load_result("hourun", _hk)
            if _hc is not None:
                import json as _json
                d = _json.loads(_hc)
                return HoudiniResult(
                    surviving=list(d.get("surviving", [])),
                    inductive=bool(d.get("inductive", False)),
                    rounds=int(d.get("rounds", 0)),
                    solver_calls=int(d.get("solver_calls", 0)),
                    exhausted=bool(d.get("exhausted", False)))
        except Exception:  # noqa: BLE001
            _hk = None
        res = run_houdini(pool, transitions, widths, init,
                          max_rounds=max_rounds, solver_budget=budget,
                          mode=mode, target=target, use_aig=use_aig,
                          use_cores=use_cores)
        try:
            if _hk is not None:
                import json as _json
                sat_cache_store.save_result("hourun", _hk, _json.dumps({
                    "surviving": list(res.surviving),
                    "inductive": bool(res.inductive),
                    "rounds": int(res.rounds),
                    "solver_calls": int(res.solver_calls),
                    "exhausted": bool(res.exhausted),
                }))
        except Exception:  # noqa: BLE001
            pass
        return res

    # Collect the FORWARD/PARK rows and their targets once.
    fwd = []
    for r in rows:
        act = getattr(r.evidence_action, "value", r.evidence_action)
        if act not in ("forward", None):
            continue
        target = always_operand(spec_module, r.property)
        if target is None:
            continue
        if _bounded_cex(target):
            continue
        fwd.append((r, target))
    if not fwd:
        return 0

    # Template-candidate enrichment: derive deterministic
    # strengthenings for the FORWARD targets (COI-sliced atom templates) and add
    # each FORWARD target to the candidate pool, because Houdini requires the
    # survivors' conjunction to ENTAIL the target (a lemma alone may not).
    target_candidates = {}
    target_wide = {}
    target_mined = {}
    try:
        from isir.verification.sat_gate.template_candidates import (
            propose_template_candidates, template_atoms,
        )
        from isir.verification.sat_gate.coi import (
            compute_support, slice_transitions,
        )
        enriched = list(candidates or [])
        seen = set(enriched)
        for _r, _target in fwd:
            try:
                _sl = slice_transitions(
                    transitions, compute_support(_target, transitions))
                _ckey = sat_cache_store.result_key({
                    "kind": "houdini-target-candidates",
                    "target": _target,
                    "t": sorted(_sl.items()),
                    "w": sorted(widths.items()),
                })
                _cc = sat_cache_store.load_result("houcand", _ckey)
                _tc = None
                if _cc is not None:
                    try:
                        _tc = json.loads(_cc)
                    except Exception:  # noqa: BLE001
                        _tc = None
                if _tc is None:
                    _tc = propose_template_candidates(_target, _sl, widths)
                    sat_cache_store.save_result(
                        "houcand", _ckey, json.dumps(_tc))
                _cands = [_target] + list(_tc)
            except Exception:  # noqa: BLE001
                _cands = [_target]
            target_candidates[_target] = _cands
            try:
                _ikey = sat_cache_store.result_key({
                    "kind": "houdini-ic3-mined",
                    "target": _target,
                    "t": sorted(transitions.items()),
                    "w": sorted(widths.items()),
                })
                _ic = sat_cache_store.load_result("houic3", _ikey)
                if _ic is not None:
                    _mined = json.loads(_ic)
                else:
                    from isir.verification.sat_gate.aig_backend import (
                        mine_isir_invariants,
                    )
                    _mined = mine_isir_invariants(transitions, widths, _target)
                    sat_cache_store.save_result("houic3", _ikey,
                                                json.dumps(_mined))
                if _mined:
                    target_mined[_target] = [_target] + list(_mined)
            except Exception:  # noqa: BLE001
                pass
            try:
                _wide = list(_cands)
                for _a in template_atoms(_sl, widths):
                    if _a not in _wide:
                        _wide.append(_a)
                if len(_wide) > len(_cands):
                    target_wide[_target] = _wide
            except Exception:  # noqa: BLE001
                pass
            for _c in _cands:
                if _c not in seen:
                    seen.add(_c)
                    enriched.append(_c)
        candidates = enriched
    except Exception:  # noqa: BLE001
        pass

    # The trigger check needs the enriched candidate pool, so apply it now.
    fwd = [(r, t) for (r, t) in fwd
           if should_trigger_houdini(r.evidence_action, candidates)]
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
        res = _run_houdini_cached(candidates)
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
        _pools = [target_candidates.get(target) or candidates]
        if target_wide.get(target):
            _pools.append(target_wide[target])
        if target_mined.get(target):
            _pools.append(target_mined[target])
        for _pool in _pools:
            res = _run_houdini_cached(_pool, target=target)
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
            break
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
