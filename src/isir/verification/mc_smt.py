# src/isir/verification/mc_smt.py
#
# SMT-route model checking (Path B, Phase 1): full-design inductive checks via
# the SAT-gate encoders — memories included — without the Kōika long path's
# operator drops.  Returns None for anything it cannot solve so the caller can
# fall back to the sby route (which then warns about the REDUCED design).

import re
from typing import Any, Dict, List, Optional
from isir.utils.logger import get_logger
from isir.verification.sat_gate.function_inliner import (
    functions_of, inline_functions, sexpr_to_string,
)
from isir.verification.sat_gate.isir_bridge import (
    widths_of, transitions_of, memories_of, memory_transitions_of,
    initial_values, always_operand,
)
from isir.verification.sat_gate import smt_encode

logger = get_logger(__name__)

# Fail-closed token gate for the SMT route: anything outside this set (e.g.
# quantifiers, unknown functions) yields None — never a wrong verdict.
_SMT_EXCLUDED = frozenset({"forall", "exists", "rec", "liveness"})
_SMT_SUPPORTED = frozenset(smt_encode.SMT_SUPPORTED_OPS)


def _smt_classify(pred: str, allowed: Optional[set] = None) -> Optional[str]:
    """Return a rejection reason if `pred` is not SMT-compilable, else None.

    ``allowed`` names user-declared blackbox functions (emitted as SMT UF
    declarations), which the token gate must not reject.
    """
    tokens = set(re.findall(r"\(([a-zA-Z_][a-zA-Z0-9_]*)\b", pred))
    for tok in tokens:
        if tok in _SMT_EXCLUDED:
            return "quantifier"
        if tok not in _SMT_SUPPORTED and not (allowed and tok in allowed):
            return "unsupported"
    return None


def _base_entail_memory(init: Dict[str, int], inv_pred, widths, memories,
                        functions=None, assumes=None) -> str:
    """BASE_ENTAIL for memory-bearing designs: Init ∧ ¬Inv over QF_ABV arrays.

    Initial memories are zero-filled constants (matches the reference
    interpreter's `nil`-initialised memories).
    """
    env: Dict[str, str] = {}
    decls = smt_encode._declare(env, widths, memories, functions=functions)
    asserts: list = []
    for name, val in init.items():
        if name in env:
            w = widths[name]
            asserts.append(f"(assert (= {env[name]} (_ bv{val} {w})))")
    for name, (elem_w, addr_w) in memories.items():
        asserts.append(
            f"(assert (= {env[name]} ((as const "
            f"(Array (_ BitVec {addr_w}) (_ BitVec {elem_w}))) (_ bv0 {elem_w}))))"
        )
    asserts += smt_encode._render_assumes(assumes, widths, env,
                                          memories=memories, functions=functions)
    asserts.append(f"(assert (not {smt_encode._pred(inv_pred, widths, env, memories, functions=functions)}))")
    return smt_encode._run_smt(
        decls + asserts, logic=("QF_AUFBV" if functions else "QF_ABV"))


def _apply_mem_transition(mem: str, expr, state, mem_state, widths):
    """Apply one memory next-state expression (ite store chain) manually.

    The reference evaluator treats ``mem_write`` as an action, not a term, so
    the composed replay evaluates the chain's condition/index/value and applies
    the store itself.
    """
    from isir.utils.expr import eval_expr
    e = expr
    if isinstance(e, str):
        from isir.utils.expr import parse_sexpr
        e = parse_sexpr(e)
    if not (isinstance(e, list) and e):
        return dict(mem_state.get(mem, {}))
    if e[0] == "ite" and len(e) == 4:
        cond, then_e, else_e = e[1], e[2], e[3]
        if eval_expr(cond, state, memories=mem_state, widths=widths):
            if isinstance(then_e, list) and then_e and then_e[0] == "mem_write":
                # nested store chain: apply all writes, action order
                chain = []
                node = then_e
                while isinstance(node, list) and node and node[0] == "mem_write":
                    chain.append(node)
                    node = node[1]
                nxt = dict(mem_state.get(mem, {}))
                for w in reversed(chain):
                    idx = eval_expr(w[2], state, memories=mem_state, widths=widths)
                    val = eval_expr(w[3], state, memories=mem_state, widths=widths)
                    nxt[idx] = val
                return nxt
            return _apply_mem_transition(mem, then_e, state, mem_state, widths)
        return _apply_mem_transition(mem, else_e, state, mem_state, widths)
    return dict(mem_state.get(mem, {}))


def _resolve_cti_memory(init, transitions, mem_transitions, widths, memories,
                        inv_pred, prop_name: str = "?", probe_k: int = 8,
                        functions=None, assumes=None, session=None,
                        env=None, primed=None):
    """Resolve a memory-design IND_STEP SAT into (reachable, replay_checked).

    Extracts the CTI models (registers + the memory reads the invariant and
    transitions depend on), probes bounded reachability of the cube, and runs
    the composed replay through the reference evaluator.
    """
    from isir.utils.expr import eval_expr
    # Multi-CTI search: block unreachable candidates and re-solve, so a
    # reachable witness is found even when z3's first model is spurious.
    blocked = []
    for _ in range(4):
        if session is not None:
            from isir.verification.sat_gate.smt_encode import (
                _collect_mem_selects, sexpr_render,
            )
            pairs: list = []
            for text in ([inv_pred] + list(transitions.values()) + list(mem_transitions.values())):
                for _mem, _idx in _collect_mem_selects(text, memories):
                    # Normalize an index expression to its rendered string so
                    # (mem, idx) is hashable/naming-stable (symbolic indexes
                    # are lists, not atoms).
                    pair = (_mem, sexpr_render(_idx))
                    if pair not in pairs:
                        pairs.append(pair)
            names = {n: env[n] for n in env}
            names.update({n + "'": primed[n] for n in primed})
            for mem, idx in pairs:
                addr_w = memories[mem][1]
                cur = f"(select {env[mem]} {smt_encode._term_at_width(idx, addr_w, widths, env, memories=memories, functions=functions)})"
                pri = f"(select {primed[mem]} {smt_encode._term_at_width(idx, addr_w, widths, primed, memories=memories, functions=functions)})"
                names[f"{mem}@{idx}"] = cur
                names[f"{mem}@{idx}'"] = pri
            _asserts = smt_encode._always_query_asserts(
                inv_pred, init, widths, memories, env, primed,
                functions=functions, base=False)
            # Block the previously tried (unreachable) CTI cubes so the
            # session re-solves for a different candidate; without this the
            # same model comes back every round.
            for _bstate, _bmem in blocked:
                _parts = [smt_encode._pred(f"(eq (read {n}) {v})", widths, env,
                                           memories=memories, functions=functions)
                          for n, v in sorted(_bstate.items())]
                _parts += [smt_encode._pred(f"(eq (mem_read {m} {idx}) {v})",
                                            widths, env, memories=memories,
                                            functions=functions)
                           for (m, idx), v in sorted(_bmem.items())]
                if _parts:
                    _conj = _parts[0]
                    for _p in _parts[1:]:
                        _conj = f"(and {_conj} {_p})"
                    _asserts.append(f"(assert (not {_conj}))")
            status, vals = session.model(_asserts, names)
            if status == "unsat":
                return None, False  # blocked ind-step UNSAT -> inductive
            if status != "sat" or not vals:
                return False, False
            s_state = {n: vals[n] for n in env if n in vals}
            s_prime = {n: vals[n + "'"] for n in primed
                       if (n + "'") in vals and n in widths}
            s_mem = {}
            s_prime_mem = {}
            for mem, idx in pairs:
                if f"{mem}@{idx}" in vals:
                    s_mem[(mem, idx)] = vals[f"{mem}@{idx}"]
                if f"{mem}@{idx}'" in vals:
                    s_prime_mem[(mem, idx)] = vals[f"{mem}@{idx}'"]
            if not s_state or not s_prime:
                return False, False
        else:
            status, s_state, s_prime, s_mem, s_prime_mem = \
                smt_encode.solve_smt_ind_step_model_with_memory(
                    inv_pred, transitions, mem_transitions, widths, memories,
                    blocked_cubes=blocked, functions=functions, assumes=assumes)
            if status == "unsat":
                return None, False  # blocked ind-step UNSAT -> inductive
            if status != "sat" or not s_state or not s_prime:
                return False, False

        parts = [f"(eq (read {n}) {v})" for n, v in sorted(s_state.items())]
        for (mem, idx), val in sorted(s_mem.items()):
            parts.append(f"(eq (mem_read {mem} {idx}) {val})")
        conj = parts[0]
        for p in parts[1:]:
            conj = f"(and {conj} {p})"
        if _ == 0:
            _log_cti(prop_name, status, s_state, s_prime, s_mem, s_prime_mem)
        probe = smt_encode.solve_smt_reachability_with_memory(
            init, transitions, mem_transitions, widths, memories, conj, probe_k,
            functions=functions, assumes=assumes, timeout=300)
        if probe == "sat":
            break
        if probe != "unsat":
            return False, False
        blocked.append((dict(s_state), dict(s_mem)))
    else:
        return False, False

    # Composed replay against the reference evaluator (registers + the
    # observed memory reads); any failure fails closed.
    try:
        mem_state = {m: {} for m in memories}
        for (mem, idx), val in s_mem.items():
            mem_state[mem][eval_expr(idx, s_state, widths=widths)] = val
        nxt = dict(s_state)
        for name, expr in transitions.items():
            nxt[name] = eval_expr(expr, s_state, memories=mem_state, widths=widths)
        nxt_mem = {m: dict(v) for m, v in mem_state.items()}
        for mem, expr in mem_transitions.items():
            nxt_mem[mem] = _apply_mem_transition(mem, expr, s_state, mem_state, widths)
        reg_ok = all(nxt.get(n) == s_prime.get(n) for n in transitions)
        mem_ok = True
        for (mem, idx), val in s_prime_mem.items():
            i = eval_expr(idx, s_state, memories=mem_state, widths=widths)
            mem_ok = mem_ok and nxt_mem.get(mem, {}).get(i) == val
        inv_ok = bool(eval_expr(inv_pred, s_state, memories=mem_state, widths=widths))
        prime_mem_state = {m: {} for m in memories}
        for (mem, idx), val in s_prime_mem.items():
            prime_mem_state[mem][eval_expr(idx, s_prime, widths=widths)] = val
        not_inv_prime = not bool(
            eval_expr(inv_pred, s_prime, memories=prime_mem_state, widths=widths))
        checked = reg_ok and mem_ok and inv_ok and not_inv_prime
    except Exception:
        return True, False
    return True, checked


def _drive_sexpr(expr, inp_map, pred_pos=False):
    """Rewrite an S-expression pinning every input to its driven value.

    Term-position input references become ``(const v)``; predicate-position
    bare 1-bit input atoms become ``true``/``false``.
    """
    from isir.utils.expr import parse_sexpr
    e = parse_sexpr(expr) if isinstance(expr, str) else expr
    if isinstance(e, str):
        if e in inp_map:
            if pred_pos:
                return "true" if inp_map[e] else "false"
            return ["const", inp_map[e]]
        return e
    if not (isinstance(e, list) and e):
        return e
    op = e[0]
    if op == "read" and len(e) == 2 and e[1] in inp_map:
        return ["const", inp_map[e[1]]]
    if op in ("and", "or", "not", "implies"):
        return [op] + [_drive_sexpr(a, inp_map, True) for a in e[1:]]
    if op in ("eq", "neq", "le", "ge", "lt", "gt"):
        return [op] + [_drive_sexpr(a, inp_map, False) for a in e[1:]]
    if op == "ite" and len(e) == 4:
        return ["ite", _drive_sexpr(e[1], inp_map, True),
                _drive_sexpr(e[2], inp_map, False),
                _drive_sexpr(e[3], inp_map, False)]
    return [op] + [_drive_sexpr(a, inp_map, False) for a in e[1:]]


def _driven_expr(expr: str, spec_module, widths) -> str:
    """Pin every input to the all-ones constant (the sby route's environment).

    Mirrors ``_force_inputs_rtl_str`` so the two encoders can be compared on
    the same input environment.  Handles both ``(read <input>)`` term
    references and bare 1-bit input atoms in predicate positions.
    """
    inp_map = {}
    for inp in getattr(spec_module, "inputs", []) or []:
        name = getattr(inp, "name", "")
        if name:
            inp_map[name] = (1 << (widths.get(name) or 1)) - 1
    if not inp_map:
        return expr
    return sexpr_to_string(_drive_sexpr(expr, inp_map))


def _assumptions_of(spec_module, prop_name: str) -> List[str]:
    """Gather the environment assumptions for a property: the module's
    `assume` directives plus the property's own `assumes` list."""
    out: List[str] = []
    for d in getattr(spec_module, "directive_ops", []) or []:
        kind = getattr(d, "kind", "") or getattr(d, "type", "")
        if kind == "assume" and getattr(d, "expression", ""):
            out.append(getattr(d, "expression"))
    prop_op = next(
        (p for p in getattr(spec_module, "property_ops", []) or []
         if getattr(p, "prop_name", "") == prop_name), None)
    for a in getattr(prop_op, "assumes", []) or []:
        if a:
            out.append(a)
    return out


def _blackbox_functions(spec_module, widths) -> Dict[str, "tuple[list, int]"]:
    """Return declared bodyless functions as ``{name: (param_widths, ret_width)}``.

    Defined (body-carrying) functions are inlined away by the function
    inliner; blackboxes become uninterpreted SMT functions (a sound
    abstraction — proofs hold for every interpretation, hence the design).
    """
    from isir.verification.sat_gate.isir_bridge import _extract_width
    out: Dict[str, "tuple[list, int]"] = {}
    for f in getattr(spec_module, "functions", []) or []:
        name = f.get("name") if isinstance(f, dict) else getattr(f, "name", None)
        body = f.get("body") if isinstance(f, dict) else getattr(f, "body", None)
        if not name or body is not None:
            continue
        params = f.get("params", []) if isinstance(f, dict) else getattr(f, "params", [])
        ret = f.get("return", "bits<1>") if isinstance(f, dict) else getattr(f, "return", "bits<1>")
        pws = [
            _extract_width(p.get("type", "bits<1>") if isinstance(p, dict) else getattr(p, "type", "bits<1>")) or 1
            for p in params
        ]
        out[name] = (pws, _extract_width(ret) or 1)
    return out


_CTI_PROBE_K = 8  # bounded-reachability depth for CTI resolution

# Design-keyed incremental-session pool: properties of one design share the
# same T preamble (declarations + transitions + directive assumptions), so the
# solver process and the preamble are reused across properties instead of
# being re-created per property.  Bounded to avoid unbounded process growth.
_SESSION_POOL: "Dict[int, object]" = {}
_SESSION_POOL_CAP = 4


def _pool_put(key: int, session) -> None:
    """Insert into the bounded pool, evicting the oldest entry at capacity."""
    if len(_SESSION_POOL) >= _SESSION_POOL_CAP:
        _oldest = next(iter(_SESSION_POOL))
        try:
            _SESSION_POOL.pop(_oldest).close()
        except Exception:
            pass
    _SESSION_POOL[key] = session
_STRENGTHEN_ROUNDS = 4  # CTI-cube negation rounds before giving up


def _cube_negation(s_state, s_mem) -> Optional[str]:
    """`(not (and (eq (read r) v) … (eq (mem_read m idx) val) …))` for a CTI cube."""
    parts = [f"(eq (read {n}) {v})" for n, v in sorted(s_state.items())]
    for (mem, idx), val in sorted((s_mem or {}).items()):
        parts.append(f"(eq (mem_read {mem} {idx}) {val})")
    if not parts:
        return None
    conj = parts[0]
    for part in parts[1:]:
        conj = f"(and {conj} {part})"
    return f"(not {conj})"


def _run_smt_transition_mc(spec_module, prop_name, operand, cond_pred, init,
                           transitions, mem_transitions, widths, memories,
                           blackboxes, assumes):
    """Two-state SMT model checking for transition-kind properties.

    BASE: init(s) AND cond(s) AND T(s,s') AND NOT operand[read->s', prev->s].
    STEP: cond(s) AND T(s,s') AND NOT operand[read->s', prev->s].
    A SAT step model's s-cube is reachability-probed (T is asserted in the
    query, so a reachable s makes the pair a genuine counterexample);
    unreachable cubes are blocked until the query is UNSAT (proved).
    """
    # One incremental session per property: the T preamble (declarations,
    # transitions, assumptions) is sent once; base/step/blocking iterations
    # are push/check/pop cycles over it.
    decls, preamble_asserts, env, primed, primed_mem = smt_encode._transition_common(
        transitions, mem_transitions, widths, memories, blackboxes, assumes)
    from isir.verification.sat_gate.smt_incremental import SmtSession
    logic = "QF_AUFBV" if blackboxes else "QF_ABV"
    session = SmtSession(decls + preamble_asserts, logic=logic)
    base = step = "unknown"
    try:
        base = session.check(smt_encode._transition_query_asserts(
            operand, cond_pred, init, widths, memories, env, primed,
            primed_mem, blackboxes, None, base=True))
        step = session.check(smt_encode._transition_query_asserts(
            operand, cond_pred, init, widths, memories, env, primed,
            primed_mem, blackboxes, None, base=False))
        _session = session
        _env, _primed = env, primed
    except Exception as e:
        logger.warning("SMT MC (transition): session query failed for '%s': %s",
                       prop_name, e)
        session.close()
        _session = None
    logger.info("SMT MC (transition): '%s' base=%s step=%s", prop_name, base, step)
    if base == "sat":
        if _session is not None:
            _session.close()
        return {"status": "counterexample", "counterexample_trace": None,
                "details": {"engine": "sat"}, "error": "Counterexample found (SAT at init)"}
    if base != "unsat":
        if _session is not None:
            _session.close()
        logger.info("SMT MC: '%s' falls back with base='%s' step='%s'.", prop_name, base, step)
        return None
    if step == "unsat":
        if _session is not None:
            _session.close()
        return {"status": "proved", "counterexample_trace": None,
                "details": {"engine": "sat"}, "error": None}
    if step != "sat":
        if _session is not None:
            _session.close()
        logger.info("SMT MC: '%s' falls back with base='%s' step='%s'.", prop_name, base, step)
        return None
    blocked = []
    for _ in range(16):
        s_mem = {}
        if _session is not None:
            names = {n: v for n, v in env.items()}
            names.update({n + "'": v for n, v in primed.items()})
            # Memory observations of the CTI: the always path resolves its
            # memory CTIs by including the (mem, select-term) values in the
            # cube; the transition path must do the same or a memory-dependent
            # CTI looks reachable from its register cube alone.
            _mempairs: list = []
            if memories:
                from isir.verification.sat_gate.smt_encode import (
                    _collect_mem_selects, sexpr_render,
                )
                _mrg = dict(env)
                _mrg.update({f"__primed_{n}": v for n, v in primed.items()})
                for _m in memories:
                    _mrg[f"__primed_{_m}"] = primed_mem[_m]
                _texts = [smt_encode._rewrite_transition_operand(operand, primed)]
                if cond_pred is not None:
                    _texts.append(cond_pred)
                _texts += list(transitions.values()) + list(mem_transitions.values())
                for _t in _texts:
                    for _m, _i in _collect_mem_selects(_t, memories):
                        _key = (_m, sexpr_render(_i))
                        if _key not in _mempairs:
                            _mempairs.append(_key)
                for _m, _i in _mempairs:
                    _aw = memories[_m][1]
                    _tm = smt_encode._term_at_width(
                        _i, _aw, widths, _mrg, memories=memories,
                        functions=blackboxes)
                    names[f"{_m}@{_i}"] = f"(select {env[_m]} {_tm})"
            status, _vals = _session.model(
                smt_encode._transition_query_asserts(
                    operand, cond_pred, init, widths, memories, _env, _primed,
                    primed_mem, blackboxes, blocked, base=False),
                names)
            # The session query binds both states; split them like the
            # one-shot solver (s_state = unprimed, s_prime = primed) so the
            # CTI cube contains only current-state names.
            _vals = _vals or {}
            s_state = {n: v for n, v in _vals.items() if n in widths}
            s_prime = {n[:-1]: v for n, v in _vals.items() if n.endswith("'")}
            for _m, _i in _mempairs:
                if f"{_m}@{_i}" in _vals:
                    s_mem[(_m, _i)] = _vals[f"{_m}@{_i}"]
        else:
            status, s_state, s_prime = smt_encode.solve_smt_transition_step_model(
                operand, cond_pred, init, transitions, mem_transitions, widths,
                memories, functions=blackboxes, assumes=assumes, blocked_cubes=blocked)
        if status == "unsat":
            if _session is not None:
                _session.close()
            logger.info("SMT MC (transition): '%s' proved via CTI blocking.", prop_name)
            return {"status": "proved", "counterexample_trace": None,
                    "details": {"engine": "sat", "cti_blocking": True}, "error": None}
        if status != "sat" or not s_state or not s_prime:
            if _session is not None:
                _session.close()
            logger.info("SMT MC: '%s' has an unresolved transition CTI; falling back.", prop_name)
            return None
        _log_cti(prop_name, "sat", s_state, s_prime, s_mem, None)
        cube = {n: v for n, v in s_state.items()}
        _parts = [f"(eq (read {n}) {v})" for n, v in sorted(cube.items())]
        for (_m, _i), _v in sorted(s_mem.items()):
            _parts.append(f"(eq (mem_read {_m} {_i}) {_v})")
        pred = _parts[0]
        for _p in _parts[1:]:
            pred = f"(and {pred} {_p})"
        if memories:
            probe = smt_encode.solve_smt_reachability_with_memory(
                init, transitions, mem_transitions, widths, memories, pred, 8,
                functions=blackboxes, assumes=assumes, timeout=300)
        else:
            probe = smt_encode.solve_smt_reachability(
                init, transitions, widths, pred, 8, functions=blackboxes, assumes=assumes)
        if probe == "sat":
            if _session is not None:
                _session.close()
            logger.info("SMT MC (transition): '%s' falsified (reachable transition CTI).", prop_name)
            return {"status": "counterexample",
                    "counterexample_trace": "cti-reachable",
                    "details": {"engine": "sat"},
                    "error": "Counterexample found (transition CTI reachable)"}
        if probe != "unsat":
            if _session is not None:
                _session.close()
            logger.info("SMT MC: '%s' has an unresolved transition CTI; falling back.", prop_name)
            return None
        blocked.append((dict(s_state), dict(s_mem)))
    if _session is not None:
        _session.close()
    logger.info("SMT MC: '%s' has an unresolved transition CTI; falling back.", prop_name)
    return None


def _attempt_strengthening(init, transitions, mem_transitions, widths, memories,
                           operand, blackboxes, assumes, prop_name,
                           session=None, env=None, primed=None):
    """Iteratively negate unreachable CTI cubes and re-run induction.

    Returns the list of added strengthening predicates when the strengthened
    invariant closes, else None (a base counterexample or a genuine reachable
    CTI: strengthening cannot help).
    """
    conjuncts = [operand]
    blocked = []
    for _round in range(_STRENGTHEN_ROUNDS):
        conj = conjuncts[0]
        for c in conjuncts[1:]:
            conj = f"(and {conj} {c})"
        if session is not None:
            base = session.check(smt_encode._always_query_asserts(
                conj, init, widths, memories, env, primed,
                functions=blackboxes, base=True))
            step = session.check(smt_encode._always_query_asserts(
                conj, init, widths, memories, env, primed,
                functions=blackboxes, base=False))
        elif memories:
            base = _base_entail_memory(init, conj, widths, memories,
                                       functions=blackboxes, assumes=assumes)
            step = smt_encode.solve_smt_ind_step_with_memory(
                conj, transitions, mem_transitions, widths, memories,
                functions=blackboxes, assumes=assumes)
        else:
            base = smt_encode.solve_smt_base_entail(
                init, conj, widths, functions=blackboxes, assumes=assumes)
            step = smt_encode.solve_smt_ind_step(
                conj, transitions, widths, functions=blackboxes, assumes=assumes)
        if base == "unsat" and step == "unsat":
            return conjuncts[1:] or None
        if base == "sat":
            return None  # genuine init counterexample: strengthening cannot help
        if step != "sat":
            return None
        if memories:
            status, s_state, s_prime, s_mem, s_prime_mem = \
                smt_encode.solve_smt_ind_step_model_with_memory(
                    conj, transitions, mem_transitions, widths, memories,
                    blocked_cubes=blocked, functions=blackboxes, assumes=assumes)
            if status != "sat" or not s_state:
                return None
            neg = _cube_negation(s_state, s_mem)
            if neg is None:
                return None
            conjuncts.append(neg)
            blocked.append((dict(s_state), dict(s_mem)))
        else:
            status, s_state, s_prime = smt_encode.solve_smt_ind_step_model(
                conj, transitions, widths, blocked_cubes=blocked,
                functions=blackboxes, assumes=assumes)
            if status != "sat" or not s_state:
                return None
            neg = _cube_negation(s_state, None)
            if neg is None:
                return None
            conjuncts.append(neg)
            blocked.append({k: v for k, v in s_state.items()})
    return None


def _log_cti(prop_name, status, s_state, s_prime, s_mem, s_prime_mem):
    """Emit the CTI models so an unresolved induction step is diagnosable."""
    if status != "sat":
        logger.warning(
            "SMT MC: no CTI model available for '%s' (model query status '%s'); "
            "see the preceding smt_encode warning for the z3 output.",
            prop_name, status)
        return
    if not s_state:
        return
    parts = [f"{n}={v}" for n, v in sorted(s_state.items())]
    if s_mem:
        parts += [f"mem[{m}@{idx}]={v}" for (m, idx), v in sorted(s_mem.items())]
    s_str = ", ".join(parts) if parts else "<empty>"
    sp_parts = [f"{n}={v}" for n, v in sorted((s_prime or {}).items())]
    if s_prime_mem:
        sp_parts += [f"mem[{m}@{idx}]={v}" for (m, idx), v in sorted(s_prime_mem.items())]
    sp_str = ", ".join(sp_parts) if sp_parts else "<empty>"
    logger.info(
        "SMT MC: CTI for '%s' — s: {%s} ; s': {%s}. "
        "Either the invariant is genuinely non-inductive (strengthen the spec) "
        "or this is an encoder artifact worth reporting.",
        prop_name, s_str, sp_str)


def run_smt_mc(spec_module, prop_name: str, input_mode: str = "free") -> Optional[Dict[str, Any]]:
    """One-shot SMT inductive check of one `always` property.

    Encodes the FULL design (registers + memories, QF_ABV) and solves
    BASE_ENTAIL (Init ∧ ¬Inv) and IND_STEP (Inv ∧ T ∧ ¬Inv′).

    Returns a model-checker-style result dict, or None when the property is
    not solvable here (caller falls back to the sby route):

    - ``{"status": "proved"}`  — both queries UNSAT: Inv is an inductive
      invariant of the full design (memories included).
    - ``{"status": "counterexample"}`` — BASE SAT: falsified at the initial
      state (the witness is the initial assignment itself).
    - ``None`` — IND_STEP SAT (a CTI that still needs the composed replay
      before it may be reported), or uncompilable/fail-closed cases.
    """

    functions = functions_of(spec_module)
    from isir.verification.sat_gate.isir_bridge import (
        transition_operand, transition_rule_condition,
    )
    trans_operand = transition_operand(spec_module, prop_name)
    trans_cond = transition_rule_condition(spec_module, prop_name) if trans_operand is not None else None
    if trans_operand is not None:
        operand = trans_operand
    else:
        operand = always_operand(spec_module, prop_name)
        if operand is None:
            return None
    try:
        operand = inline_functions(operand, functions)
    except Exception:
        pass
    operand = operand if isinstance(operand, str) else sexpr_to_string(operand)
    blackboxes = _blackbox_functions(spec_module, widths_of(spec_module))
    assumes = _assumptions_of(spec_module, prop_name)
    if _smt_classify(operand, allowed=set(blackboxes)):
        return None
    for a in assumes:
        if _smt_classify(a, allowed=set(blackboxes)):
            return None

    widths = widths_of(spec_module)
    transitions = {k: inline_functions(v, functions) for k, v in transitions_of(spec_module).items()}
    memories = memories_of(spec_module)
    mem_transitions = {
        k: inline_functions(v, functions) for k, v in memory_transitions_of(spec_module).items()
    }
    # A memory with no mem_write rule keeps its contents.  Make the identity
    # explicit: the transition path (and the memory-aware reachability solver)
    # would otherwise leave that memory's primed array unconstrained.
    from isir.utils.expr import parse_sexpr as _parse
    for _m in memories:
        mem_transitions.setdefault(_m, _parse(f"(read {_m})"))
    init = initial_values(spec_module)

    from isir.verification.sat_gate.isir_bridge import (
        transition_operand, transition_rule_condition,
    )
    trans_operand = transition_operand(spec_module, prop_name)
    if trans_operand is not None:
        trans_cond = transition_rule_condition(spec_module, prop_name)
        if trans_cond is not None:
            try:
                trans_cond = inline_functions(trans_cond, functions)
            except Exception:
                pass
            _cond_str = (trans_cond if isinstance(trans_cond, str)
                         else sexpr_to_string(trans_cond))
            if _smt_classify(_cond_str, allowed=set(blackboxes)):
                return None  # fail closed: the sby route handles it
        # _rewrite_transition_operand works on list S-expressions (strings
        # would leave `read` unprimed): parse the inlined operand back.
        from isir.utils.expr import parse_sexpr
        _op = parse_sexpr(operand) if isinstance(operand, str) else operand
        return _run_smt_transition_mc(
            spec_module, prop_name, _op, trans_cond,
            init, transitions, mem_transitions, widths, memories,
            blackboxes, assumes)

    if input_mode == "driven":
        # Pin every free input to all-ones (the sby route's environment), so
        # the dual-encoder cross-check compares like with like.
        operand = _driven_expr(operand, spec_module, widths)
        transitions = {k: _driven_expr(v, spec_module, widths) for k, v in transitions.items()}
        mem_transitions = {k: _driven_expr(v, spec_module, widths) for k, v in mem_transitions.items()}

    if trans_operand is not None:
        return _run_smt_transition_mc(
            spec_module, prop_name, trans_operand, trans_cond,
            init, transitions, mem_transitions, widths, memories,
            blackboxes, assumes)

    # Incremental reuse across properties: the T preamble (declarations +
    # transitions + directive assumptions) is identical for every property of
    # a design, so one pooled z3 session serves all of them, each property
    # inside its own push/pop scope.  Falls back to the one-shot solvers if
    # the session cannot start.
    _always_session = None
    try:
        from isir.verification.sat_gate.smt_incremental import SmtSession as _SmtSession
        decls, pre_asserts, env, primed = smt_encode._always_common(
            transitions, mem_transitions, widths, memories,
            functions=blackboxes, assumes=assumes)
        logic = "QF_AUFBV" if blackboxes else "QF_ABV"
        _key = hash("\n".join(decls + pre_asserts) + logic)
        _always_session = _SESSION_POOL.get(_key)
        if _always_session is None:
            _always_session = _SmtSession(decls + pre_asserts, logic=logic)
            _pool_put(_key, _always_session)
    except Exception:
        _always_session = None
    try:
        if _always_session is not None:
            base = _always_session.check(smt_encode._always_query_asserts(
                operand, init, widths, memories, env, primed,
                functions=blackboxes, base=True))
            step = _always_session.check(smt_encode._always_query_asserts(
                operand, init, widths, memories, env, primed,
                functions=blackboxes, base=False))
        elif memories:
            base = _base_entail_memory(init, operand, widths, memories,
                                       functions=blackboxes, assumes=assumes)
            step = smt_encode.solve_smt_ind_step_with_memory(
                operand, transitions, mem_transitions, widths, memories,
                functions=blackboxes, assumes=assumes)
        else:
            base = smt_encode.solve_smt_base_entail(init, operand, widths,
                                                    functions=blackboxes,
                                                    assumes=assumes)
            step = smt_encode.solve_smt_ind_step(operand, transitions, widths,
                                                 functions=blackboxes,
                                                 assumes=assumes)
    except Exception as e:  # fail-closed: never emit a wrong verdict
        logger.warning("SMT MC route could not compile '%s': %s", prop_name, e)
        return None

    details = {"engine": "sat"}
    if base == "unsat" and step == "unsat":
        logger.info("SMT MC: '%s' is an inductive invariant of the full design.", prop_name)
        return {"status": "proved", "counterexample_trace": None,
                "details": details, "error": None}
    if base == "sat":
        logger.info("SMT MC: '%s' is falsified at the initial state.", prop_name)
        return {"status": "counterexample", "counterexample_trace": None,
                "details": details, "error": "Counterexample found (SAT at init)"}
    # IND_STEP SAT under the free-variable step can be a FALSE POSITIVE for a
    # property whose check inputs are universally quantified: the shared-free-
    # variable step is sound but incomplete.  Re-check with the correct
    # forall-induction, using the spec's other always-properties as strengthening.
    if base == "unsat" and step == "sat":
        try:
            from isir.verification.sat_gate.quantified_induction import (
                prove_spec_property,
            )
            _qb, _qs = prove_spec_property(spec_module, prop_name)
            if _qb == "unsat" and _qs == "unsat":
                logger.info("SMT MC: '%s' proved via quantified ∀-induction.", prop_name)
                return {"status": "proved", "counterexample_trace": None,
                        "details": {"engine": "sat", "quantified": True},
                        "error": None}
        except Exception:  # noqa: BLE001
            pass
    # IND_STEP SAT: a counterexample-to-induction.  Resolve it with the
    # reachability probe + composed replay; report a counterexample only when
    # both checks pass, otherwise fall back.
    if base == "unsat" and step == "sat" and memories:
        reachable, replay_ok = _resolve_cti_memory(
            init, transitions, mem_transitions, widths, memories, operand,
            prop_name=prop_name, probe_k=_CTI_PROBE_K, functions=blackboxes,
            assumes=assumes,
            session=_always_session if _always_session is not None else None,
            env=env if _always_session is not None else None,
            primed=primed if _always_session is not None else None)
        if reachable is None:
            logger.info(
                "SMT MC: '%s' is an inductive invariant (all memory CTI models "
                "were spurious and the strengthened ind-step is UNSAT).", prop_name)
            return {"status": "proved", "counterexample_trace": None,
                    "details": {"engine": "sat", "cti_blocking": True},
                    "error": None}
        if reachable is True and replay_ok:
            logger.info("SMT MC: '%s' falsified (memory CTI reachable + composed replay).", prop_name)
            return {"status": "counterexample",
                    "counterexample_trace": "cti-reachable (composed replay verified)",
                    "details": details, "error": "Counterexample found (CTI + composed replay)"}
        strengthening = _attempt_strengthening(
            init, transitions, mem_transitions, widths, memories, operand,
            blackboxes, assumes, prop_name,
            session=_always_session if _always_session is not None else None,
            env=env if _always_session is not None else None,
            primed=primed if _always_session is not None else None)
        if strengthening:
            logger.info(
                "SMT MC: '%s' proved after strengthening with %d unreachable-CTI "
                "conjuncts (e.g. the first: %s).",
                prop_name, len(strengthening), strengthening[0][:80])
            return {"status": "proved", "counterexample_trace": None,
                    "details": {"engine": "sat", "strengthened": True,
                                "strengthening": strengthening},
                    "error": None}
        logger.info(
            "SMT MC: '%s' has an unresolved memory CTI (unreachable within the "
            "%d-step probe bound, or the composed replay failed); falling back.",
            prop_name, _CTI_PROBE_K)
        return None
    if base == "unsat" and step == "sat" and not memories:
        from isir.verification.sat_gate.cti_probe import resolve_cti
        _log_cti(prop_name, *smt_encode.solve_smt_ind_step_model(
            operand, transitions, widths, functions=blackboxes,
            assumes=assumes) + (None, None))
        reachable, replay_ok = resolve_cti(
            init, transitions, widths, operand, 8,
            functions=blackboxes, assumes=assumes,
            session=_always_session, env=env if _always_session is not None else None,
            primed=primed if _always_session is not None else None)
        if reachable is None:
            logger.info(
                "SMT MC: '%s' is an inductive invariant (all CTI models were "
                "spurious and the strengthened ind-step is UNSAT).", prop_name)
            return {"status": "proved", "counterexample_trace": None,
                    "details": {"engine": "sat", "cti_blocking": True},
                    "error": None}
        if reachable is True and replay_ok:
            logger.info("SMT MC: '%s' falsified (CTI reachable + composed replay).", prop_name)
            return {"status": "counterexample",
                    "counterexample_trace": "cti-reachable (composed replay verified)",
                    "details": details, "error": "Counterexample found (CTI + composed replay)"}
        strengthening = _attempt_strengthening(
            init, transitions, mem_transitions, widths, memories, operand,
            blackboxes, assumes, prop_name,
            session=_always_session if _always_session is not None else None,
            env=env if _always_session is not None else None,
            primed=primed if _always_session is not None else None)
        if strengthening:
            logger.info(
                "SMT MC: '%s' proved after strengthening with %d unreachable-CTI "
                "conjuncts (e.g. the first: %s).",
                prop_name, len(strengthening), strengthening[0][:80])
            return {"status": "proved", "counterexample_trace": None,
                    "details": {"engine": "sat", "strengthened": True,
                                "strengthening": strengthening},
                    "error": None}
        logger.info("SMT MC: '%s' has an unresolved counterexample-to-induction; falling back.", prop_name)
        return None
    logger.info(
        "SMT MC: '%s' falls back with base='%s' step='%s' (neither a proof, a "
        "base counterexample, nor a resolved induction step — typically a z3 "
        "query failure; see the preceding warnings for the query output).",
        prop_name, base, step)
    return None
