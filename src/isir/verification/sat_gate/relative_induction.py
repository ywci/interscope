# src/isir/verification/sat_gate/relative_induction.py
#
# COI-guided relative-induction decomposer:
# support/COI discovery (reusing coi.compute_support/slice_transitions),
# dependency graph over candidate predicates and a deterministic schedule.

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, FrozenSet, Iterable, List, Optional, Tuple

from isir.verification.sat_gate.coi import compute_support, read_names


@dataclass
class DependencyGraph:
    """Nodes: candidate names (+ ``target``); edges: node -> dependencies."""
    nodes: Tuple[str, ...]
    edges: Dict[str, FrozenSet[str]] = field(default_factory=dict)
    supports: Dict[str, FrozenSet[str]] = field(default_factory=dict)

    def dependencies_of(self, node: str) -> FrozenSet[str]:
        return self.edges.get(node, frozenset())

    def to_dict(self) -> dict:
        return {"nodes": list(self.nodes),
                "edges": {k: sorted(v) for k, v in self.edges.items()},
                "supports": {k: sorted(v) for k, v in self.supports.items()}}


def build_dependency_graph(candidates: Dict[str, str],
                           target: Optional[str],
                           transitions: Dict[str, str],
                           memories: Optional[dict] = None) -> DependencyGraph:
    """Candidate ``name -> predicate`` plus optional target predicate.

    A candidate depends on another candidate when the other's predicate reads
    a register in the candidate's (transitively closed) support.
    """
    memories = memories or {}
    nodes = list(candidates)
    if target is not None:
        nodes = nodes + ["target"]
    preds = dict(candidates)
    if target is not None:
        preds["target"] = target

    supports = {n: compute_support(p, transitions, memories)
                for n, p in preds.items()}
    reads = {n: read_names(p) for n, p in preds.items()}

    edges: Dict[str, FrozenSet[str]] = {}
    for n in nodes:
        if n == "target":
            edges[n] = frozenset()
            continue
        deps = {d for d in candidates if d != n and (reads[d] & supports[n])}
        edges[n] = frozenset(deps)
    return DependencyGraph(nodes=tuple(nodes), edges=edges, supports=supports)


def schedule(graph: DependencyGraph) -> List[List[str]]:
    """Deterministic dependency layers: a node follows every node it depends on.

    Cyclic groups are returned together in one final layer (the relative-
    induction obligation for a cycle is checked as a mutually-dependent slice).
    """
    remaining = set(graph.nodes)
    done: set = set()
    layers: List[List[str]] = []
    while remaining:
        wave = sorted(n for n in remaining
                      if not (graph.dependencies_of(n) & remaining))
        if not wave:
            layers.append(sorted(remaining))
            break
        layers.append(wave)
        done |= set(wave)
        remaining -= set(wave)
    return layers


def sliced_transitions(node: str, graph: DependencyGraph,
                       transitions: Dict[str, str]) -> Dict[str, str]:
    """The transition equations of the node's support registers only."""
    from isir.verification.sat_gate.coi import slice_transitions
    return slice_transitions(transitions, graph.supports.get(node, frozenset()))


@dataclass
class LocalCheckResult:
    candidate: str
    status: str                      # "unsat" (inductive) | "sat" | "unknown"
    seconds: float = 0.0
    core: List[str] = field(default_factory=list)
    cache_hit: bool = False
    screen: str = ""                 # positive-example screen (PASS/FAIL/SKIPPED)

    @property
    def inductive(self) -> bool:
        return self.status == "unsat"


def local_obligation_cnf(candidate: str, support_preds: List[str],
                         transitions: Dict[str, str],
                         widths: Dict[str, int]):
    """``(H_j ∧ H_{j+1})(s) ∧ T(s,s') ∧ ¬H_j(s')`` as a CNF.

    ``H_j`` is the candidate; ``H_{j+1}`` its support strengthening (the
    predicates of the candidates it depends on).
    """
    from isir.verification.sat_gate.compile_dyn import (
        compile_transitions, lower_pred,
    )
    from isir.verification.sat_gate.houdini_assembler import _conjoin

    t_blaster, primed_map = compile_transitions(transitions, widths)
    b = t_blaster.copy()
    conj = _conjoin([candidate] + list(support_preds))
    av = lower_pred(conj, b, widths)
    b.cnf.add([av])
    cp = lower_pred(candidate, b, widths, name_map=primed_map)
    b.cnf.add([-cp])
    return b.cnf


_LOCAL_CACHE: Dict[tuple, "LocalCheckResult"] = {}


def _slice_fingerprint(transitions: Dict[str, str], widths: Dict[str, int]) -> str:
    import hashlib
    blob = repr((sorted(transitions.items()), sorted(widths.items())))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]


def clear_local_cache() -> None:
    _LOCAL_CACHE.clear()


def _solve_local_with_core(candidate: str, support_preds: List[str],
                           transitions: Dict[str, str],
                           widths: Dict[str, int]):
    """Solve the local obligation with candidate-activation assumptions.

    Returns ``(status, core)`` where ``core`` is the failed-assumption core
    (the predicate names whose activation literals are in the UNSAT core).
    """
    from isir.verification.sat_gate.compile_dyn import (
        compile_transitions, lower_pred)
    from isir.verification.sat_gate.solver_cadical import IncrementalSolver

    t_blaster, primed = compile_transitions(transitions, widths)
    b = t_blaster.copy()
    acts: Dict[int, str] = {}
    for p in [candidate] + list(support_preds):
        v = lower_pred(p, b, widths)
        a = b.cnf.new_var()
        b.cnf.add([-a, v])
        acts[a] = p
    cp = lower_pred(candidate, b, widths, name_map=primed)
    assumptions = list(acts) + [-cp]

    s = IncrementalSolver(b.cnf.clauses)
    try:
        r = s.solve(assumptions=assumptions)
        core_terms = (s.get_core() or []) if r is False else []
    finally:
        s.delete()
    if r is False:
        return "unsat", sorted(acts[x] for x in core_terms if x in acts)
    if r is True:
        return "sat", []
    return "unknown", []


def check_local_relative_induction(candidate: str, support_preds: List[str],
                                   transitions: Dict[str, str],
                                   widths: Dict[str, int],
                                   use_cache: bool = True) -> LocalCheckResult:
    """Solve one local relative-induction obligation.

    Uses solver_cadical assumptions (candidate activation literals) and
    failed-core extraction.  Results are memoized by (slice fingerprint,
    candidate, support set) — B6 structural memoization;
    ``LocalCheckResult.cache_hit`` records a hit.
    """
    import time
    from dataclasses import replace as _replace

    key = (_slice_fingerprint(transitions, widths), candidate,
           tuple(support_preds))
    if use_cache:
        hit = _LOCAL_CACHE.get(key)
        if hit is not None:
            return _replace(hit, cache_hit=True, seconds=0.0)

    t0 = time.time()
    try:
        status, core = _solve_local_with_core(
            candidate, support_preds, transitions, widths)
    except Exception:
        status, core = "unknown", []
    res = LocalCheckResult(candidate=candidate, status=status,
                           seconds=time.time() - t0, core=core)
    if use_cache and status in ("unsat", "sat"):
        _LOCAL_CACHE[key] = res
    return res


def check_relative_induction_schedule(graph: "DependencyGraph",
                                      predicates: Dict[str, str],
                                      transitions: Dict[str, str],
                                      widths: Dict[str, int],
                                      candidate_checks_budget: int = 64,
                                      local_check_budget: Optional[int] = None,
                                      max_slices_per_obligation: Optional[int] = None
                                      ) -> List[LocalCheckResult]:
    """Run the scheduled local checks (support strengthening from the graph).

    A candidate's support strengthening is the set of candidates it depends on
    (its dependencies in the B1 graph).  Bounded by ``candidate_checks_budget``
    (or ``local_check_budget`` when given); ``max_slices_per_obligation`` caps
    the number of schedule layers (slices) considered.
    """
    budget = (candidate_checks_budget if local_check_budget is None
              else local_check_budget)
    layers = schedule(graph)
    if max_slices_per_obligation is not None:
        layers = layers[:max_slices_per_obligation]
    out: List[LocalCheckResult] = []
    for layer in layers:
        for node in layer:
            if node not in predicates or len(out) >= budget:
                continue
            deps = sorted(graph.dependencies_of(node))
            support_preds = [predicates[d] for d in deps if d in predicates]
            out.append(check_local_relative_induction(
                predicates[node], support_preds, transitions, widths))
    return out


def relative_induction_settings(config) -> dict:
    """The resolved sat_gating.houdini.relative_induction config section."""
    hg = ((config.get("sat_gating") or {}).get("houdini") or {})
    return dict(hg.get("relative_induction") or {})


def apply_positive_example_screen(results: List[LocalCheckResult],
                                  positive_examples: List[Dict[str, int]],
                                  widths: Optional[Dict[str, int]] = None,
                                  ) -> List[LocalCheckResult]:
    """Mandatory for relative induction: a fragment excluding all known positive
    examples is vacuous -> reject (status unknown, never UNSAT).

    ``SKIPPED`` (no positive examples) is kept as-is: callers must fall back to
    the monolithic check for such fragments and must not accept them.
    """
    from isir.verification.sat_gate.houdini_assembler import sanity_screen

    for r in results:
        sc = sanity_screen(r.candidate, positive_examples or [], widths)
        r.screen = sc
        if sc == "FAIL":
            r.status = "unknown"
    return results


def compose_and_certify(results: List[LocalCheckResult],
                        transitions: Dict[str, str],
                        widths: Dict[str, int],
                        init: Dict[str, int]) -> dict:
    """Compose the accepted local fragments and run the full T3 certification.

    Local slices are never accepted as global proofs; only the composed
    conjunction's BASE_ENTAIL + IND_STEP + DRAT check counts.
    """
    from isir.verification.sat_gate.houdini_assembler import (
        _conjoin, certify_conjunction,
    )

    accepted = [r.candidate for r in results
                if r.status == "unsat" and r.screen != "FAIL"]
    conj = _conjoin(accepted) if accepted else None
    cert = (certify_conjunction(conj, transitions, widths, init)
            if conj else {"base": "unknown", "step": "unknown",
                          "certified": False})
    return {
        "conjunction": conj,
        "fragments": list(accepted),
        "rejected": [r.candidate for r in results
                     if r.status == "unsat" and r.screen == "FAIL"],
        "cert": cert,
        "certified": bool(cert.get("certified")),
    }


def check_local_relative_induction_memory(candidate: str,
                                          support_preds: List[str],
                                          transitions: Dict[str, str],
                                          mem_transitions: Dict[str, str],
                                          widths: Dict[str, int],
                                          memories: Dict[str, tuple],
                                          functions=None,
                                          assumes=None) -> LocalCheckResult:
    """``(H_j ∧ H_{j+1})(s) ∧ T_mem(s,s') ∧ ¬H_j(s')`` over QF_ABV arrays."""
    import time
    from isir.verification.sat_gate import smt_encode as se
    from isir.utils.expr import parse_sexpr
    from isir.verification.sat_gate.houdini_assembler import _conjoin

    t0 = time.time()
    try:
        decls, pre, env, primed, primed_mem = se._transition_common(
            transitions, mem_transitions, widths, memories,
            functions, assumes)
        asserts = list(pre)
        conj = _conjoin([candidate] + list(support_preds))
        asserts.append(
            f"(assert {se._pred(conj, widths, env, memories=memories, functions=functions)})")
        merged = dict(env)
        merged.update({f"__primed_{n}": v for n, v in primed.items()})
        for m in (memories or {}):
            merged[f"__primed_{m}"] = primed_mem[m]
        tr = se._rewrite_transition_operand(parse_sexpr(candidate), primed)
        asserts.append(
            f"(assert (not {se._pred(tr, widths, merged, memories=memories, functions=functions)}))")
        status = se._run_smt(decls + asserts,
                             logic=("QF_AUFBV" if functions else "QF_ABV"))
    except Exception:
        status = "unknown"
    return LocalCheckResult(candidate=candidate, status=status,
                            seconds=time.time() - t0)
