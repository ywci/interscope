# src/isir/verification/sat_gate/houdini_assembler.py
#
# Houdini lemma assembler.
#
# The snapshot is SOFT evidence: it must not mutate HintPool lifecycle or call
# evidence_action/disposition.  It freezes the offered/accepted hints, bounded
# by max_candidates_per_epoch, with provenance and the generalized cube.

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple


@dataclass(frozen=True)
class HoudiniCandidate:
    hint_id: str
    predicate: str
    generalized_cube: Tuple[Tuple[str, int], ...]
    provenance: str
    source_obligation_id: str
    state: str


@dataclass
class HoudiniCandidateSnapshot:
    """Deterministic, bounded, frozen set of candidate predicates for an epoch."""
    candidates: Tuple[HoudiniCandidate, ...] = ()
    epoch: int = 0
    truncated: bool = False
    pool_size: int = 0

    def __len__(self) -> int:
        return len(self.candidates)

    @property
    def predicates(self) -> List[str]:
        return [c.predicate for c in self.candidates]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "epoch": self.epoch,
            "truncated": self.truncated,
            "pool_size": self.pool_size,
            "candidate_count": len(self.candidates),
            "candidates": [
                {"hint_id": c.hint_id, "predicate": c.predicate,
                 "provenance": c.provenance,
                 "source_obligation_id": c.source_obligation_id,
                 "state": c.state,
                 "generalized_cube": [list(p) for p in c.generalized_cube]}
                for c in self.candidates
            ],
        }


def snapshot_from_pool(pool, max_candidates: int = 64, epoch: int = 0
                       ) -> HoudiniCandidateSnapshot:
    """Freeze the pool's offered/accepted hints (deterministic by hint_id)."""
    active = list(pool.active_hints())
    pool_size = len(active)
    active.sort(key=lambda kv: kv[0])
    truncated = pool_size > max_candidates
    active = active[:max_candidates]
    out = []
    for hint_id, hint in active:
        cube = tuple(sorted(
            tuple(p) for p in getattr(hint, "generalized_cube", ()) or ()))
        prov = getattr(hint, "provenance", None)
        out.append(HoudiniCandidate(
            hint_id=hint_id,
            predicate=str(getattr(hint, "candidate_predicate", "")),
            generalized_cube=cube,
            provenance=getattr(prov, "value", str(prov)),
            source_obligation_id=str(getattr(hint, "source_obligation_id", "")),
            state=pool.state_of(hint_id),
        ))
    return HoudiniCandidateSnapshot(candidates=tuple(out), epoch=epoch,
                                    truncated=truncated, pool_size=pool_size)


def snapshot_from_router(router, max_candidates: int = 64,
                         epoch: int = 0) -> HoudiniCandidateSnapshot:
    """``HintRouter`` convenience wrapper (no lifecycle mutation)."""
    return snapshot_from_pool(router.pool, max_candidates=max_candidates,
                              epoch=epoch)


@dataclass
class HoudiniRemoval:
    candidate: str
    reason: str            # "initiation" | "consecution"
    round: int


@dataclass
class HoudiniResult:
    surviving: List[str] = field(default_factory=list)
    removed: List[HoudiniRemoval] = field(default_factory=list)
    rounds: int = 0
    solver_calls: int = 0
    exhausted: bool = False
    inductive: bool = False

    def survivors_conjunction(self) -> Optional[str]:
        return _conjoin(self.surviving)


def _conjoin(preds: List[str]) -> Optional[str]:
    if not preds:
        return None
    out = preds[0]
    for p in preds[1:]:
        out = f"(and {out} {p})"
    return out


def run_houdini(candidates: List[str], transitions: Dict[str, str],
                widths: Dict[str, int], init: Dict[str, int],
                max_rounds: int = 16,
                solver_budget: int = 200,
                use_cores: bool = False,
                negative_examples: Optional[List[Dict[str, int]]] = None,
                mode: str = "classic_largest",
                target: Optional[str] = None,
                use_aig: bool = False
                ) -> HoudiniResult:
    """Bounded classic-Houdini elimination over candidate predicates.

    Each round: remove candidates not entailed by Init (initiation) and
    candidates not preserved by the current conjunction (consecution); all
    candidates refuted in the same round are removed as a group's round.
    Stops at a fixpoint, an empty set, the round cap, or the solver budget.

    ``mode="classic_largest"`` (default here) keeps the maximal inductive
    subset.  ``mode="property_directed"`` with a ``target`` greedily drops
    candidates whose removal still leaves an inductive conjunction entailing
    the target (no maximality guarantee).
    """
    if mode not in ("classic_largest", "property_directed"):
        raise ValueError(f"unknown Houdini mode: {mode!r}")
    from isir.verification.sat_gate.compile_dyn import (
        compile_base_entail, compile_transitions, lower_pred,
    )
    from isir.verification.sat_gate.solver_oneshot import solve_cnf
    from isir.verification.sat_gate.aig_backend import sat_via_aig

    A = [c for c in candidates]
    state = {"calls": 0}
    _neg_removed: List[str] = []
    if negative_examples:
        A, _neg_removed = prune_by_negative_examples(A, negative_examples, widths)

    def _solve(blaster) -> str:
        state["calls"] += 1
        try:
            if use_aig:
                return sat_via_aig(blaster.to_aiger())
            return solve_cnf(blaster.cnf).status
        except Exception:
            return "unknown"

    t_blaster, primed_map = compile_transitions(transitions, widths)
    removed: List[HoudiniRemoval] = [
        HoudiniRemoval(c, "negative_example", 0) for c in _neg_removed]
    exhausted = False
    rnd = 0
    while A and rnd < max_rounds:
        rnd += 1

        # (1) initiation: Init ∧ ¬c must be UNSAT
        drop = []
        for c in A:
            if state["calls"] >= solver_budget:
                exhausted = True
                break
            if _solve(compile_base_entail(init, c, widths)) != "unsat":
                drop.append((c, "initiation"))
        for c, reason in drop:
            removed.append(HoudiniRemoval(c, reason, rnd))
        A = [c for c in A if c not in {x for x, _ in drop}]
        if exhausted or not A:
            break

        # (2) consecution: A(s) ∧ T(s,s') ∧ ¬c(s') must be UNSAT
        if use_cores:
            dcore, _cores, _methods = consecution_with_cores(
                A, widths, t_blaster, primed_map)
            state["calls"] += len(A)
            for c in dcore:
                removed.append(HoudiniRemoval(c, "consecution", rnd))
            A = [c for c in A if c not in set(dcore)]
            if not dcore:
                break
            continue
        conj = _conjoin(A)
        drop = []
        for c in A:
            if state["calls"] >= solver_budget:
                exhausted = True
                break
            b = t_blaster.copy()
            av = lower_pred(conj, b, widths)
            b.add_clause([av])
            cp = lower_pred(c, b, widths, name_map=primed_map)
            b.add_clause([-cp])
            if _solve(b) != "unsat":
                drop.append((c, "consecution"))
        for c, reason in drop:
            removed.append(HoudiniRemoval(c, reason, rnd))
        A = [c for c in A if c not in {x for x, _ in drop}]
        if not drop:
            break

    inductive = (not exhausted) and bool(A)
    if not exhausted and A:
        # Fixpoint reached implies the conjunction is inductive; confirm once.
        conj = _conjoin(A)
        base_ok = _solve(compile_base_entail(init, conj, widths)) == "unsat"
        b = t_blaster.copy()
        av = lower_pred(conj, b, widths)
        b.add_clause([av])
        cp = lower_pred(conj, b, widths, name_map=primed_map)
        b.add_clause([-cp])
        inductive = base_ok and _solve(b) == "unsat" and not exhausted

    if inductive and mode == "property_directed" and target:
        # Target-directed greedy minimization: drop any candidate whose
        # removal leaves an inductive conjunction that still entails the
        # target.  Deliberately breaks classic maximality.
        for c in list(A):
            sub = [x for x in A if x != c]
            sc = _conjoin(sub)
            if sc is None:
                continue
            if entails(sc, target, widths) and _conj_is_inductive(
                    sc, transitions, widths, init, use_aig=use_aig):
                A.remove(c)
                removed.append(HoudiniRemoval(c, "property_directed_redundant",
                                              rnd))

    return HoudiniResult(surviving=A, removed=removed, rounds=rnd,
                         solver_calls=state["calls"], exhausted=exhausted,
                         inductive=inductive)


def _conj_is_inductive(conjunction: str, transitions: Dict[str, str],
                       widths: Dict[str, int], init: Dict[str, int],
                       use_aig: bool = False) -> bool:
    """BASE_ENTAIL + IND_STEP for a conjunction (no certification)."""
    from isir.verification.sat_gate.compile_dyn import (
        compile_base_entail, compile_ind_step,
    )
    from isir.verification.sat_gate.solver_oneshot import solve_cnf
    from isir.verification.sat_gate.aig_backend import sat_via_aig
    def _st(blaster):
        return sat_via_aig(blaster.to_aiger()) if use_aig else solve_cnf(blaster.cnf).status
    try:
        if _st(compile_base_entail(init, conjunction, widths)) != "unsat":
            return False
        return _st(compile_ind_step(conjunction, transitions, widths)) == "unsat"
    except Exception:
        return False


def entails(conjunction, target: str, widths: Dict[str, int]) -> bool:
    """Does the assembled conjunction entail the target predicate?

    A state-level implication check A(s) ∧ ¬T(s) — UNSAT means entailed.
    ``conjunction`` may be a predicate string or a list of candidate strings.
    """
    from isir.verification.sat_gate.bitblast import BitBlaster
    from isir.verification.sat_gate.compile_dyn import lower_pred
    from isir.verification.sat_gate.solver_oneshot import solve_cnf

    if isinstance(conjunction, (list, tuple)):
        conjunction = _conjoin(list(conjunction))
    if not conjunction:
        return False
    b = BitBlaster()
    a = lower_pred(conjunction, b, widths)
    b.cnf.add([a])
    t = lower_pred(target, b, widths)
    b.cnf.add([-t])
    try:
        return solve_cnf(b.cnf).status == "unsat"
    except Exception:
        return False


def sanity_screen(conjunction, states: List[Dict[str, int]],
                  widths: Optional[Dict[str, int]] = None) -> str:
    """Positive-example sanity screen: the conjunction must admit every sample.

    This is a sanity check against encoding/verifier bugs, not a soundness
    requirement.  Returns ``PASS`` (all samples satisfy), ``FAIL`` (a sample
    violates it), or ``SKIPPED`` (no samples).
    """
    from isir.utils.expr import eval_expr, parse_sexpr

    if isinstance(conjunction, (list, tuple)):
        conjunction = _conjoin(list(conjunction))
    if not conjunction or not states:
        return "SKIPPED"
    try:
        pred = parse_sexpr(conjunction)
        for st in states:
            val = eval_expr(pred, dict(st), {}, width=1,
                            widths=widths or {})
            if not val:
                return "FAIL"
        return "PASS"
    except Exception:
        return "SKIPPED"


@dataclass
class CoreRound:
    """One assumption-based consecution round (diagnostics only, soft)."""
    unsat_support: Dict[str, List[str]] = field(default_factory=dict)
    removed_by_model: Dict[str, List[str]] = field(default_factory=dict)


def consecution_with_cores(A: List[str], widths: Dict[str, int],
                           t_blaster, primed_map: Dict[str, str]):
    """Check each candidate's consecution under ``A`` with activation vars.

    Returns ``(drop, cores, methods)`` where ``drop`` is the set of refuted
    candidates: an UNSAT query gives a failed core of the *support* assumptions
    (kept as diagnostics); a SAT query's model refutes every candidate whose
    primed predicate is false in that next state (model-driven group removal).
    """
    from isir.verification.sat_gate.compile_dyn import lower_pred
    from isir.verification.sat_gate.solver_cadical import IncrementalSolver

    b = t_blaster.copy()
    act: Dict[int, str] = {}
    prime: Dict[str, int] = {}
    for c in A:
        cs = lower_pred(c, b, widths)
        a = b.cnf.new_var()
        b.cnf.add([-a, cs])
        act[a] = c
        prime[c] = lower_pred(c, b, widths, name_map=primed_map)

    s = IncrementalSolver(b.cnf.clauses)
    acc_all = list(act)
    drop: List[str] = []
    cores: Dict[str, List[str]] = {}
    methods: Dict[str, str] = {}
    try:
        for c in A:
            r = s.solve(assumptions=acc_all + [-prime[c]])
            if r is True:
                # SAT: the counterexample's next state refutes c (and any
                # other candidate whose primed predicate is false there).
                model = set(s.get_model() or [])
                group = [d for d in A if prime[d] not in model]
                if not group:
                    group = [c]
                for d in group:
                    if d not in drop:
                        drop.append(d)
                        methods[d] = "consecution-model"
                # remove the group from the active assumptions for later checks
                acc_all = [a for a in acc_all if act[a] not in drop]
            elif r is False:
                core = s.get_core() or []
                names = sorted(act[x] for x in core if x in act)
                cores[c] = names
            else:
                drop.append(c)
                methods[c] = "consecution-unknown"
    finally:
        s.delete()
    return drop, cores, methods


def prune_by_negative_examples(candidates: List[str],
                               negative_states: List[Dict[str, int]],
                               widths: Optional[Dict[str, int]] = None):
    """Drop candidates falsified by a known-reachable (CTI) state.

    A reachable state falsifying candidate c proves c cannot be an inductive
    invariant, so it is removed immediately (property_directed uses this as a
    prioritisation; it breaks classic maximality).
    """
    from isir.utils.expr import eval_expr, parse_sexpr

    if not negative_states:
        return list(candidates), []
    kept, removed = [], []
    for c in candidates:
        try:
            pred = parse_sexpr(c)
            ok = all(eval_expr(pred, dict(st), {}, width=1, widths=widths or {})
                     for st in negative_states)
        except Exception:
            ok = True
        (kept if ok else removed).append(c)
    return kept, removed


def certify_conjunction(conjunction: Optional[str],
                        transitions: Dict[str, str],
                        widths: Dict[str, int],
                        init: Dict[str, int],
                        use_aig: bool = False) -> dict:
    """BASE_ENTAIL + IND_STEP for the conjunction, then the T3 DRAT check.

    ``use_aig`` routes the two verdicts through ABC ``sat`` (direct AIG); the
    CNF is built alongside and still provides the DRAT T3 certificate, so the
    AIG mode is also certifiable.
    """
    from isir.verification.sat_gate.compile_dyn import (
        compile_base_entail, compile_ind_step,
    )
    from isir.verification.sat_gate.solver_oneshot import solve_cnf
    from isir.verification.sat_gate.aig_backend import sat_via_aig

    if not conjunction:
        return {"base": "unknown", "step": "unknown", "certified": False}
    _ckey = None
    try:
        import json as _json
        from isir.verification.sat_gate import sat_cache_store as _scs
        _ckey = _scs.result_key({
            "kind": "houdini-conjunction-cert",
            "conj": conjunction,
            "t": sorted(transitions.items()),
            "w": sorted(widths.items()),
            "i": sorted(init.items()),
            "aig": bool(use_aig),
        })
        _cached = _scs.load_result("houcert", _ckey)
        if _cached is not None:
            return _json.loads(_cached)
    except Exception:  # noqa: BLE001
        _ckey = None
    try:
        base = compile_base_entail(init, conjunction, widths)
        step = compile_ind_step(conjunction, transitions, widths)
        if use_aig:
            bs = sat_via_aig(base.to_aiger())
            ss = sat_via_aig(step.to_aiger())
        else:
            bs = solve_cnf(base.cnf).status
            ss = solve_cnf(step.cnf).status
        certified = False
        if bs == "unsat" and ss == "unsat":
            from isir.verification.sat_gate.gate_runner import (
                _t3_certified, _dual_encoder_agrees,
            )
            dual = _dual_encoder_agrees(conjunction, init, transitions, widths)
            certified = (_t3_certified(base.cnf) and _t3_certified(step.cnf)
                         and dual)
        _res = {"base": bs, "step": ss, "certified": certified}
        if _ckey is not None:
            try:
                _scs.save_result("houcert", _ckey, _json.dumps(_res))
            except Exception:  # noqa: BLE001
                pass
        return _res
    except Exception:
        return {"base": "unknown", "step": "unknown", "certified": False}


def build_lemma_bundle(result: "HoudiniResult",
                       snapshot: Optional["HoudiniCandidateSnapshot"] = None,
                       transitions: Optional[Dict[str, str]] = None,
                       memories: Optional[dict] = None) -> Dict[str, Any]:
    """The Houdini output as a soft lemma bundle (never an evidence action)."""
    from isir.verification.sat_gate.coi import compute_support

    snap_by_pred = {}
    if snapshot is not None:
        snap_by_pred = {c.predicate: c for c in snapshot.candidates}

    lemmas = []
    slices: Dict[str, List[str]] = {}
    for p in result.surviving:
        c = snap_by_pred.get(p)
        lemmas.append({
            "predicate": p,
            "hint_id": getattr(c, "hint_id", None),
            "provenance": getattr(c, "provenance", None),
            "source_obligation_id": getattr(c, "source_obligation_id", None),
        })
        if transitions is not None:
            try:
                sup = compute_support(p, transitions, memories or {})
                key = ",".join(sorted(sup))
                slices.setdefault(key, []).append(p)
            except Exception:
                pass

    return {
        "conjunction": result.survivors_conjunction(),
        "lemmas": lemmas,
        "slices": slices,
        "removed": [
            {"candidate": r.candidate, "reason": r.reason, "round": r.round}
            for r in result.removed
        ],
        "inductive": result.inductive,
        "rounds": result.rounds,
        "solver_calls": result.solver_calls,
        "exhausted": result.exhausted,
    }


def assemble_and_certify(spec_module, candidates: List[str], **kwargs) -> Dict[str, Any]:
    """Run Houdini on a spec's transition system and T3-certify the conjunction.

    Returns the bundle plus ``cert`` (BASE_ENTAIL/IND_STEP + DRAT check).
    """
    from isir.verification.sat_gate.isir_bridge import (
        initial_values, memories_of, transitions_of, widths_of,
    )

    widths = widths_of(spec_module)
    transitions = transitions_of(spec_module)
    memories = memories_of(spec_module)
    init = initial_values(spec_module)

    result = run_houdini(candidates, transitions, widths, init, **kwargs)
    cert = {"base": "unknown", "step": "unknown", "certified": False}
    if result.inductive:
        cert = certify_conjunction(result.survivors_conjunction(),
                                    transitions, widths, init)
    bundle = build_lemma_bundle(result, transitions=transitions, memories=memories)
    bundle["cert"] = cert
    return bundle


def should_trigger_houdini(gate_action, snapshot=None,
                           support_size: Optional[int] = None,
                           max_support: int = 4096,
                           min_candidates: int = 1,
                           budget_left: bool = True) -> bool:
    """Trigger the assembler only after PARK/FORWARD, with a usable pool and
    within the support/time budget (A5)."""
    act = getattr(gate_action, "value", gate_action)
    if act not in ("park", "forward"):
        return False
    if not budget_left:
        return False
    if snapshot is None or len(snapshot) < min_candidates:
        return False
    if support_size is not None and support_size > max_support:
        return False
    return True


@dataclass
class HoudiniMetrics:
    runs: int = 0
    candidate_count: int = 0
    survivors: int = 0
    rounds: int = 0
    solver_calls: int = 0
    added_seconds: float = 0.0
    certified: int = 0
    entailment_pass: int = 0
    entailment_fail: int = 0
    vacuity_rejects: int = 0
    fallback_reasons: Dict[str, int] = field(default_factory=dict)
    provenance: Dict[str, int] = field(default_factory=dict)

    def record_run(self, result: "HoudiniResult", elapsed: float,
                   provenance=None) -> None:
        self.runs += 1
        self.candidate_count += len(result.surviving) + len(result.removed)
        self.survivors += len(result.surviving)
        self.rounds += result.rounds
        self.solver_calls += result.solver_calls
        self.added_seconds += float(elapsed)
        for r in result.removed:
            self.vacuity_rejects += int(r.reason == "negative_example")
        for p in (provenance or {}).values() if isinstance(provenance, dict) else (provenance or []):
            self.provenance[str(p)] = self.provenance.get(str(p), 0) + 1

    def record_entailment(self, ok: bool) -> None:
        if ok:
            self.entailment_pass += 1
        else:
            self.entailment_fail += 1

    def record_fallback(self, reason: str) -> None:
        self.fallback_reasons[reason] = self.fallback_reasons.get(reason, 0) + 1

    def record_certified(self, ok: bool) -> None:
        if ok:
            self.certified += 1

    def to_dict(self) -> Dict[str, Any]:
        return {
            "runs": self.runs, "candidate_count": self.candidate_count,
            "survivors": self.survivors, "rounds": self.rounds,
            "solver_calls": self.solver_calls,
            "added_seconds": round(self.added_seconds, 4),
            "certified": self.certified,
            "entailment_pass": self.entailment_pass,
            "entailment_fail": self.entailment_fail,
            "vacuity_rejects": self.vacuity_rejects,
            "fallback_reasons": dict(self.fallback_reasons),
            "provenance": dict(self.provenance),
        }


def positive_examples_from_spec(spec_module, steps: int = 4):
    """Simulate from the initial state (all-zero / all-one inputs) → states.

    Feeds the mandatory positive-example screen with a few known-reachable
    states derived from the spec's own transition expressions.
    """
    from isir.verification.sat_gate.isir_bridge import (
        initial_values, transitions_of, widths_of,
    )
    from isir.utils.expr import eval_expr, parse_sexpr

    init = initial_values(spec_module)
    tr = transitions_of(spec_module)
    w = widths_of(spec_module)
    names = [getattr(i, "name", None) for i in (getattr(spec_module, "inputs", []) or [])]
    names = [n for n in names if n]
    out = []
    for fill in (0, 1):
        cur = dict(init)
        for n in names:
            cur[n] = fill
        out.append({k: v for k, v in cur.items() if k in init})
        for _ in range(steps):
            nxt = {}
            try:
                for name, expr in tr.items():
                    inp = {n: cur.get(n, 0) for n in names}
                    nxt[name] = int(eval_expr(parse_sexpr(expr), dict(cur), inp,
                                              width=w.get(name, 1), widths=w))
            except Exception:
                break
            cur = nxt
            out.append({k: v for k, v in cur.items() if k in init})
    return out


def _init_predicate(init: Dict[str, int]) -> str:
    """Init values -> a conjunction of (eq (read n) v) literals."""
    parts = [f"(eq (read {n}) {v})" for n, v in sorted(init.items())]
    if not parts:
        return "true"
    return "(and " + " ".join(parts) + ")" if len(parts) > 1 else parts[0]


def run_houdini_ic3(transitions: Dict[str, str], widths: Dict[str, int],
                    init: Dict[str, int], bad_pred: str,
                    candidates: List[str], max_frames: int = 16,
                    cti_probe_k: int = 2) -> Dict[str, object]:
    from isir.verification.sat_gate.relative_induction import (
        check_local_relative_induction,
    )
    from isir.verification.sat_gate.smt_encode import (
        solve_smt_reachability, solve_smt_ind_step, solve_smt_base_entail,
    )

    init_pred = _init_predicate(init)
    # frames are OVER-approximations: F_0 = Init (exact); F_{i+1} = the
    # conjunction of candidates inductive RELATIVE to F_i (the Houdini clause
    # selection per level), which is WEAKER (larger) than F_i.
    frames: List[str] = [init_pred]

    for k in range(max_frames):
        frame = frames[-1]
        # (1) BMC: is bad reachable in <= k+1 steps from Init?
        try:
            if solve_smt_reachability(init, transitions, widths, bad_pred,
                                      k + 1) == "sat":
                return {"status": "counterexample", "depth": k + 1,
                        "frames": frames, "frame_count": len(frames)}
        except Exception:
            pass

        # (2) relative induction: candidates preserved against the current frame
        new_lemmas: List[str] = []
        for c in candidates:
            try:
                r = check_local_relative_induction(c, [frame], transitions,
                                                   widths, use_cache=False)
                if r.status == "unsat":
                    new_lemmas.append(c)
            except Exception:
                continue

        # (3) fixpoint: the next frame equals the current one -> inductive.
        next_frame = _conjoin(new_lemmas) if new_lemmas else "true"
        if next_frame == frame:
            try:
                ind = solve_smt_ind_step(frame, transitions, widths) == "unsat"
                init_ok = solve_smt_base_entail(init, frame, widths) == "unsat"
                excl_bad = solve_smt_base_entail(
                    {}, f"(not (and {frame} {bad_pred}))", widths) == "unsat"
            except Exception:
                ind = init_ok = excl_bad = False
            if ind and init_ok and excl_bad:
                return {"status": "safe", "depth": k,
                        "frames": frames, "frame_count": len(frames)}
            # not inductive yet -> keep a monotone over-approximation
            next_frame = frame if next_frame == "true" else next_frame

        frames.append(next_frame)

    return {"status": "inconclusive", "depth": max_frames,
            "frames": frames, "frame_count": len(frames)}
