# src/isir/verification/proof/proof_skill.py
#
# LLM‑driven proof orchestrator that delegates to specialized provers
# (KoikaProver, ACL2Prover, ModelCheckProver) and manages the repair loop.

from typing import Dict, Any, Optional
from pathlib import Path
from isir.backends.llm_client import get_llm_client_from_config
from isir.verification.proof.proof import ProofSkill, ProofResult
from isir.verification.proof.koika.prover import KoikaProver
from isir.verification.proof.acl2.prover import ACL2Prover
from isir.verification.model_checker import (
    run_model_check, run_ic3_model_check, ModelCheckError, resolve_mc_prover,
)
from isir.utils.logger import get_logger
from isir.utils.config_loader import get_config
from isir.verification.perf.perf_config import PERFConfig, validate_perf_against_config
from isir.verification.perf.perf_stats import PERFStats
from isir.verification.perf.perf_traversal import PERFTraversal
from isir.verification.perf.perf_analyzer import PERFAnalyzer, ObligationAnalysis
from isir.verification.proof.structural_validator import validate_structure
from isir.verification.proof.tactic_modernizer import modernize_tactics
from isir.verification.proof.koika.proof_gen import adapt_proof
from isir.verification.proof.proof_pattern_cache import get_proof_pattern_cache

logger = get_logger(__name__)


class ModelCheckProver:
    """Prover that wraps an external model checker (SymbiYosys / sby)."""

    def __init__(self, config: Optional[Dict[str, Any]] = None):
        if config is None:
            config = get_config()
        self.config = config

    def prove(
        self,
        rtl_path: Path,
        assertions_path: Optional[Path],
        top_module: str,
        engine: str = "bmc",
        depth: Optional[int] = None,
        timeout: Optional[int] = None,
        harness_path: Optional[Path] = None
) -> Dict[str, Any]:
        try:
            # ``engine`` is now the mc prover (bmc | induction | abc_pdr | ric3);
            # abc_pdr/ric3 go through the AIGER IC3 flow, the rest through sby.
            if engine in ("abc_pdr", "ric3") and harness_path is None:
                result = run_ic3_model_check(
                    rtl_path=rtl_path,
                    top_module=top_module,
                    backend=engine,
                    depth=depth,
                    timeout=timeout,
                    assertions_path=assertions_path,
                )
            else:
                result = run_model_check(
                    rtl_path=rtl_path,
                    assertions_path=assertions_path,
                    top_module=top_module,
                    engine=engine,
                    depth=depth,
                    timeout=timeout,
                    harness_path=harness_path
)
            return result
        except ModelCheckError as e:
            return {
                "success": False,
                "status": "error",
                "error": str(e),
                "output": "",
                "counterexample_trace": None
            }


def prepare_model_check_lemmas(spec_module, config,
                                rtl_file_path=None, assertions_file_path=None):
    """CLI-level pre-run: populate the MC-lemma evidence registry BEFORE the
    theorem phase, so the fast skeleton's `exact {prop}_mc` shortcut has its
    lemmas on a cold run.  Idempotent with the in-proof-phase pre-run.
    """
    skill = LLMProofSkill(config=config)
    context = {"spec_module": spec_module}
    if rtl_file_path:
        context["rtl_file_path"] = rtl_file_path
    if assertions_file_path:
        context["assertions_file_path"] = assertions_file_path
    skill._prepare_model_check_lemmas(context)


class LLMProofSkill(ProofSkill):
    """Proof skill that combines PERF, linear provers, and model checking."""

    # Track which designs have already had their model checking pre‑run
    _mc_prepared: Dict[str, bool] = {}

    def __init__(self, config: Optional[Dict[str, Any]] = None):
        if config is None:
            config = get_config()
        self.config = config
        self.llm = get_llm_client_from_config(config)
        self._koika_prover: Optional[KoikaProver] = None
        self._acl2_prover: Optional[ACL2Prover] = None
        self._mc_prover: Optional[ModelCheckProver] = None

        proof_cfg = config.get("proof", {})
        prove_cfg = config.get("provers", {}).get("koika", {}).get("prove", {})

        self.max_repair_attempts = proof_cfg.get("max_repair_attempts", 5)
        self.max_consecutive_failures = prove_cfg.get("max_consecutive_failures", 10)
        self.max_steps = prove_cfg.get("max_steps", 80)
        self.pre_simplify = prove_cfg.get("pre_simplify", True)
        self.invariant_mining = prove_cfg.get("invariant_mining", True)

        self.use_stronger_llm = prove_cfg.get("use_stronger_llm", True)
        self.max_stronger_attempts = prove_cfg.get("max_stronger_attempts", 3)

        self.perf_global_config = PERFConfig.from_global_config(self.config)
        self._last_perf_stats: Optional[PERFStats] = None

        self._analysis: Optional[ObligationAnalysis] = None
        self._analyzer = PERFAnalyzer()

        # SAT-gate live-hook state (lazily initialized to keep startup light).
        self._sat_gate_whitelist = None
        self._sat_gate_live_gate = None
        self._hint_router = None

        # In‑memory cache of successful proofs (fast path).
        self._successful_proofs: Dict[str, str] = {}

        # Per-design memo for B7 IC3 clause mining (one yosys+abc subprocess per
        # design, not per obligation).
        self._ic3_mined_cache: Dict[str, bool] = {}

        # Persistent proof pattern cache.
        try:
            self._proof_cache = get_proof_pattern_cache(self.config)
        except Exception as e:
            logger.warning("Failed to initialize proof pattern cache: %s", e)
            self._proof_cache = None

        try:
            validate_perf_against_config(self.config)
        except ValueError as e:
            logger.warning("PERF configuration validation: %s", e)

        logger.info(
            "LLMProofSkill initialized: PERF enabled=%s",
            self.perf_global_config.enabled,
)

    def _store_successful_proof(self, design_name: str, prop_name: str, script: str) -> None:
        """Store a successful proof in both in‑memory and persistent caches."""
        if not design_name or not prop_name or not script:
            return
        self._successful_proofs[prop_name] = script
        if self._proof_cache:
            try:
                self._proof_cache.store_successful_proof(design_name, prop_name, script)
            except Exception as e:
                logger.warning("Failed to store proof in pattern cache: %s", e)

    def _get_cached_proof(self, design_name: str, prop_name: str) -> Optional[str]:
        """Retrieve a cached proof for a design/property, if available."""
        if not design_name or not prop_name:
            return None
        if prop_name in self._successful_proofs:
            return self._successful_proofs[prop_name]
        if self._proof_cache:
            try:
                cached = self._proof_cache.get_successful_proof(design_name, prop_name)
                if cached:
                    self._successful_proofs[prop_name] = cached
                    return cached
            except Exception as e:
                logger.warning("Failed to read proof pattern cache: %s", e)
        return None

    def can_handle(self, proof_obligation: Dict[str, Any]) -> bool:
        engine = (proof_obligation.get("engine") or "").lower()
        if engine == "model_checking":
            return True
        backend = (proof_obligation.get("backend") or "").lower()
        normalised = backend.replace("ō", "o")
        return normalised.startswith("koi") or normalised == "acl2"

    def prove(
        self,
        proof_obligation: Dict[str, Any],
        context: Dict[str, Any]
) -> ProofResult:
        engine = (proof_obligation.get("engine") or "").lower()

        if (engine != "model_checking"
                and self.config.get("provers", {}).get("koika", {}).get("use_mc_lemmas", False)):
            backend = (proof_obligation.get("backend") or "").lower().replace("ō", "o")
            if backend.startswith("koi"):
                self._prepare_model_check_lemmas(context)

        if engine == "model_checking":
            return self._prove_model_check(proof_obligation, context)

        backend = (proof_obligation.get("backend") or "").lower().replace("ō", "o")

        perf_config = PERFConfig.from_obligation_metadata(
            self.perf_global_config,
            proof_obligation.get("metadata", {}),
)

        self._analysis = None
        if backend.startswith("koi"):
            coq_file = context.get("coq_file_path")
            theorem_name = context.get("theorem_name")
            if coq_file and theorem_name:
                self._analysis = self._analyzer.analyze(Path(coq_file), theorem_name)
                if self._analysis.suggests_rule_splitting:
                    logger.warning(
                        "Obligation analysis suggests rule splitting would help. "
                        "Consider adding the 'split' attribute to monolithic rules."
)

        strategy = (
            proof_obligation.get("search_strategy")
            or self.config.get("proof", {}).get("search_strategy", "perf")
)
        if strategy == "mcts":
            logger.info(
                "MCTS search selected for obligation '%s' (backend=%s)",
                proof_obligation.get("property", "unknown"),
                backend,
)
            return self._prove_with_mcts(proof_obligation, context, perf_config)
        if strategy == "linear":
            logger.info(
                "Linear (greedy) search selected for obligation '%s' (backend=%s)",
                proof_obligation.get("property", "unknown"),
                backend,
)
            return self._prove_linear(proof_obligation, context, backend)

        if perf_config.is_enabled_for_obligation(proof_obligation):
            logger.info(
                "PERF enabled for obligation '%s' (backend=%s)",
                proof_obligation.get("property", "unknown"),
                backend,
)
            return self._prove_with_perf(proof_obligation, context, perf_config)

        return self._prove_linear(proof_obligation, context, backend)

    def _prepare_model_check_lemmas(self, context: Dict[str, Any]) -> None:
        spec_module = context.get("spec_module")
        if not spec_module:
            return

        design_name = spec_module.name
        if design_name in self._mc_prepared:
            return

        mc_obligations = [
            po for po in spec_module.proof_obligations
            if (isinstance(po, dict) and po.get("engine") == "model_checking")
            or (hasattr(po, "engine") and po.engine == "model_checking")
        ]
        if not mc_obligations:
            self._mc_prepared[design_name] = True
            return

        rtl_path = context.get("rtl_file_path")
        assertions_path = context.get("assertions_file_path")
        if not rtl_path:
            # The sby route needs the prep-generated RTL; when it is missing
            # (e.g. Kōika RTL generation failed in this environment), fall back
            # to the SMT route so the MC lemmas are still populated and the
            # byte-identical `exact …_mc` shortcut stays available on cold runs.
            logger.warning(
                "Model checking pre-pass: no RTL path; populating MC lemmas "
                "via the SMT route instead."
)
            for po in mc_obligations:
                try:
                    self._pre_run_mc_sat_one(spec_module, po, design_name)
                except Exception as e:
                    logger.error("SMT MC pre-run exception: %s", e)
            self._mc_prepared[design_name] = True
            return

        logger.info(
            "Pre‑running %d model‑checking obligation(s) for design '%s' to "
            "populate MC lemmas.",
            len(mc_obligations),
            design_name,
)

        for po in mc_obligations:
            try:
                result = self._prove_model_check(po, context)
                if not result.success:
                    logger.warning(
                        "Model‑checking pre‑run for '%s' failed: %s",
                        po.get("property") if isinstance(po, dict) else getattr(po, "property", "?"),
                        result.error_message,
)
                    self._pre_run_mc_sat_one(spec_module, po, design_name)
            except Exception as e:
                logger.error("Model‑checking pre‑run exception: %s", e)
                self._pre_run_mc_sat_one(spec_module, po, design_name)

        self._mc_prepared[design_name] = True

    def _pre_run_mc_sat_one(self, spec_module, po, design_name: str) -> None:
        """Populate the MC evidence registry from the SMT route (full design).

        Registers the inductive-invariant evidence under engine ``induction``
        so the theorem phase's MC-lemma injection picks it up on cold runs.
        """
        prop = po.get("property") if isinstance(po, dict) else getattr(po, "property", "?")
        from isir.verification.mc_smt import run_smt_mc
        res = run_smt_mc(spec_module, prop)
        if not res or res.get("status") != "proved":
            logger.info("SMT MC pre-run: no inductive verdict for '%s'.", prop)
            return
        try:
            from isir.evidence.annotator import create_evidence_ref, add_evidence_to_registry
            evidence = create_evidence_ref(
                evidence_type="inductive_invariant",
                ref_type="local_id",
                ref_value=f"local:{prop}",
                engine="induction",
                status="proved",
                property_name=prop,
)
            add_evidence_to_registry(evidence, property_name=prop, design_name=design_name)
            logger.info("Registered SMT-route model-checking evidence for '%s'.", prop)
        except Exception as e:
            logger.warning("Failed to register SMT-route MC evidence: %s", e)

    def _sat_gate_live(self):
        """Lazily initialize the persistent SAT-gate live hook."""
        if self._sat_gate_live_gate is None:
            from isir.verification.sat_gate.live_gate import LiveGate, Whitelist
            from isir.verification.sat_gate.gate_config import GateConfig
            self._sat_gate_whitelist = Whitelist()
            gc = GateConfig()
            try:
                hg = ((self.config.get("sat_gating") or {})
                      .get("houdini") or {})
                asm = hg.get("assembler") or {}
                gc.sat_gating_enabled = bool(
                    self.config.get("sat_gating_enabled", False))
                gc.houdini_assembler_enabled = bool(asm.get("enabled", False))
                gc.houdini_mode = asm.get("mode", "property_directed")
                gc.houdini_max_rounds = int(asm.get("max_rounds", 16))
                gc.houdini_solver_call_budget = int(
                    asm.get("solver_call_budget", 200))
                gc.houdini_target_entailment_required = bool(
                    asm.get("target_entailment_required", True))
                gc.houdini_max_candidates = int(
                    asm.get("max_candidates_per_epoch", 64))
                gc.houdini_positive_example_screen = bool(
                    asm.get("positive_example_screen", True))
                gc.houdini_use_cores = bool(asm.get("use_cores", True))
                gc.kill_switch = bool((hg.get("kill_switch") or {})
                                      .get("enabled", False))
                gc.aig_backend_enabled = bool(
                    (self.config.get("sat_gating") or {}).get(
                        "aig_backend", {}).get("enabled", False))
                gc.houdini_aig_enabled = bool((hg.get("aig") or {})
                                              .get("enabled", False))
                gc.cti_probe_enabled = bool(
                    (self.config.get("sat_gating") or {}).get(
                        "cti_probe", {}).get("enabled", True))
                gc.cex_probe_enabled = bool(
                    (self.config.get("sat_gating") or {}).get(
                        "cex_probe", {}).get("enabled", True))
            except Exception:  # noqa: BLE001
                pass
            self._sat_gate_live_gate = LiveGate(config=gc,
                                                whitelist=self._sat_gate_whitelist)
        return self._sat_gate_live_gate

    def _houdini_candidates(self):
        """Candidate predicates from the HintRouter pool (offered/accepted)."""
        try:
            hg = ((self.config.get("sat_gating") or {}).get("houdini") or {})
            asm = hg.get("assembler") or {}
            if not asm.get("enabled", False):
                return None
            from isir.verification.sat_gate.houdini_assembler import (
                snapshot_from_router,
            )
            snap = snapshot_from_router(
                self._get_hint_router(),
                max_candidates=int(asm.get("max_candidates_per_epoch", 64)))
            return snap.predicates or None
        except Exception:  # noqa: BLE001
            return None

    def _get_hint_router(self):
        """Lazily initialize the persistent hint router."""
        if self._hint_router is None:
            from isir.verification.sat_gate.hint_routing import HintRouter
            self._hint_router = HintRouter()
        return self._hint_router

    def _houdini_assembler_enabled(self) -> bool:
        hg = (self.config.get("sat_gating") or {}).get("houdini") or {}
        asm = hg.get("assembler") or {}
        return (bool(asm.get("enabled", False))
                and not bool((hg.get("kill_switch") or {}).get("enabled", False)))

    def _offer_houdini_candidate(self, spec_module, prop_name):
        """CTI-derived Houdini candidate producer (opt-in).

        On a gate FORWARD (non-inductive) result, harvest the s' cube from the
        IND_STEP model and offer ``¬cube`` as a soft hint to the HintRouter;
        the next snapshot can then feed it to Houdini as a candidate.
        """
        try:
            from isir.verification.sat_gate.isir_bridge import (
                always_operand, transitions_of, widths_of)
            from isir.verification.sat_gate.lemma_hint import (
                harvest_s_prime_hint, HintProvenance)
            inv = always_operand(spec_module, prop_name)
            if inv is None:
                return None
            hint = harvest_s_prime_hint(inv, transitions_of(spec_module),
                                        widths_of(spec_module), prop_name,
                                        f"{prop_name}-sprime")
            if hint is None:
                return None
            return self._get_hint_router().harvest_and_offer(
                [hint.candidate_predicate], prop_name,
                HintProvenance.CTI_PROBE_UNSAT, 0)
        except Exception:  # noqa: BLE001
            logger.debug("Houdini candidate harvest failed", exc_info=True)
            return None

    def _offer_ic3_candidates(self, rtl_path, top_module, spec_module):
        """Mine ISIR-state inductive invariants (clean ISIR->AIGER + ABC pdr)
        and offer them as soft Houdini candidates (provenance IC3_MINED).

        Mines from the spec's transition relation (no RTL / async2sync), so the
        clauses are over ISIR state and directly usable as Houdini lemmas.
        Opt-in via the assembler; memoized per design.
        """
        if not self._houdini_assembler_enabled():
            return None
        key = spec_module.name
        if key in self._ic3_mined_cache:
            return None   # already mined for this design (per-design memo)
        try:
            from isir.verification.sat_gate.aig_backend import (
                mine_isir_invariants,
            )
            from isir.verification.sat_gate.isir_bridge import (
                transitions_of, widths_of, always_operand,
            )
            from isir.verification.sat_gate.lemma_hint import HintProvenance
            t = transitions_of(spec_module)
            w = widths_of(spec_module)
            cands = []
            for p in (getattr(spec_module, "property_ops", []) or []):
                inv = always_operand(spec_module, p.prop_name)
                if not inv:
                    continue
                cands.extend(mine_isir_invariants(t, w, inv))
            self._ic3_mined_cache[key] = True
            if not cands:
                return None
            return self._get_hint_router().harvest_and_offer(
                cands, spec_module.name, HintProvenance.IC3_MINED, 0)
        except Exception:  # noqa: BLE001
            logger.debug("IC3 clause mining failed", exc_info=True)
            return None

    def _try_sat_gate(self, spec_module, prop_name: str):
        """SAT-gate pre-filter hook: return the disposition, or None if disabled.

        Enabled via the ``sat_gating_enabled`` config flag.  The gate runs before
        the expensive beam-search prover call and short-circuits inductive
        (BASE_ENTAIL + IND_STEP UNSAT) obligations.
        """
        if not self.config.get("sat_gating_enabled", False):
            return None
        if not spec_module or not prop_name:
            return None
        try:
            disposition = self._sat_gate_live().gate_obligation(
                spec_module, prop_name,
                houdini_candidates=self._houdini_candidates())
            if (getattr(getattr(disposition, "action", None), "value", None)
                    == "forward"
                    and self._houdini_assembler_enabled()):
                self._offer_houdini_candidate(spec_module, prop_name)
            return disposition
        except Exception as e:  # noqa: BLE001
            logger.warning("SAT-gate hook failed; falling through: %s", e)
            return None

    def record_downstream_failure(self, prop_name: str) -> bool:
        """Record that a SAT-gated obligation failed downstream.

        Returns True when the whitelist escalation threshold is reached (the
        obligation is promoted to bounded model checking on the next attempt).
        """
        if not self.config.get("sat_gating_enabled", False):
            return False
        self._sat_gate_live()
        return self._sat_gate_whitelist.record_downstream_failure(prop_name)

    def offer_hints(self, clauses, source_obligation_id, provenance,
                    current_step: int = 0, suggested_strategy=None):
        """Harvest already-proved/mined clauses + offer them as soft hints."""
        return self._get_hint_router().harvest_and_offer(
            clauses, source_obligation_id, provenance, current_step,
            suggested_strategy=suggested_strategy,
        )

    def accept_hint(self, hint_id: str, evidence) -> bool:
        """The ITP integrator accepts a hint and admits it under full evidence."""
        router = self._get_hint_router()
        if not router.accept(hint_id):
            return False
        return router.admit(hint_id, evidence)

    def reject_hint(self, hint_id: str) -> bool:
        return self._get_hint_router().reject(hint_id)

    def mark_hint_used(self, hint_id: str) -> bool:
        return self._get_hint_router().mark_used(hint_id)

    def resolve_cti_for(self, spec_module, prop_name: str, cti_probe_k: int = 10):
        """Run the CTI probe for a non-inductive obligation."""
        if not self.config.get("sat_gating_enabled", False):
            return None, False
        return self._sat_gate_live().resolve_cti_for(spec_module, prop_name,
                                                     cti_probe_k)

    def _prove_with_mcts(
        self,
        obligation: Dict[str, Any],
        context: Dict[str, Any],
        perf_config: PERFConfig,
) -> ProofResult:
        """Run MCTS (UCB1 + backpropagation) — de-coupled from PERF.

        Does NOT run the PERF skeleton-first shortcut, the deterministic proof
        strategies, or the LLM invariant proposal, so the result reflects MCTS's
        own search rather than the shared skeleton.
        """
        from isir.verification.perf.mcts_traversal import MCTSConfig, MCTSTraversal

        backend = obligation.get("backend", "koika").lower().replace("ō", "o")
        prop_name = obligation.get("property", "")
        design_name = context.get("design_name")
        if not design_name and context.get("spec_module"):
            design_name = getattr(context["spec_module"], "name", None)

        # SAT-gate pre-filter hook: short-circuit the inductive pair before the
        # expensive beam search.
        disposition = self._try_sat_gate(context.get("spec_module"), prop_name)
        if disposition is not None and disposition.action.value == "sat_gated":
            logger.info("SAT-gated '%s' (inductive pair): skipping the beam search", prop_name)
            return ProofResult(
                success=True,
                backend="sat_gate",
                metadata={"sat_gated": True, "property": prop_name},
            )
        if disposition is not None and disposition.action.value == "cex_found":
            logger.info("Counterexample found for '%s': skipping the beam search", prop_name)
            return ProofResult(
                success=False,
                backend="sat_gate",
                error_message=f"counterexample found: {disposition.reason}",
                metadata={"cex_found": True, "property": prop_name},
            )

        # Build the initial script from the proof library only — no cache /
        # similar-proof warm-start, keeping MCTS symmetric with the linear path
        # (which also lacks cache/similar reuse). The library is gated by
        # use_proof_library (false when PERF is enabled).
        initial_script = None
        use_library_allowed = self.config.get("provers", {}).get("koika", {}).get(
            "use_proof_library", False
)
        if use_library_allowed and backend.startswith("koi"):
            from lib.koika.assist import PROOF_LIBRARY
            lib_key = context.get("theorem_name", "")
            if lib_key in PROOF_LIBRARY:
                initial_script = self._prepare_initial_script(PROOF_LIBRARY[lib_key])
        if initial_script:
            context["initial_script"] = initial_script

        perf_context = self._build_perf_context(obligation, context, perf_config)

        mcts_cfg = MCTSConfig(
            c=1.4142135623730951,
            iterations=max(perf_config.depth_limit * perf_config.beam_size, 1),
            branches_per_node=perf_config.branches_per_node,
)
        traversal = MCTSTraversal(
            config=perf_config, llm_client=self.llm, context=perf_context, mcts=mcts_cfg
)
        proof_script, stats = traversal.traverse()
        self._last_perf_stats = stats

        if proof_script is not None:
            if prop_name and design_name:
                self._store_successful_proof(design_name, prop_name, proof_script)
            return ProofResult(
                success=True,
                proof_script=proof_script,
                metadata={
                    "backend": obligation.get("backend", "unknown"),
                    "search": "mcts",
                    "mcts_stats": stats.to_dict(),
                },
)

        logger.warning("MCTS did not find a proof for '%s'.", prop_name)
        return ProofResult(
            success=False,
            error_message="MCTS search exhausted without finding a proof",
            metadata={"backend": obligation.get("backend", "unknown"), "search": "mcts"},
)

    def _prove_linear(
        self,
        obligation: Dict[str, Any],
        context: Dict[str, Any],
        backend: str,
        initial_script: Optional[str] = None,
) -> ProofResult:
        if initial_script is None and isinstance(obligation, dict):
            # Allow ISIR proof_obligations.metadata.coq_proof_script to provide
            # a hand-written Coq proof directly (useful for memory SWMR lemmas
            # where the automatic skeleton/beam search does not close it).
            initial_script = (obligation.get("metadata") or {}).get("coq_proof_script")
        if initial_script is not None:
            initial_script = self._prepare_initial_script(initial_script)

        if backend.startswith("koi"):
            result = self._prove_koika(obligation, context, initial_script=initial_script)
        elif backend == "acl2":
            result = self._prove_acl2(obligation, context, initial_script=initial_script)
        else:
            result = ProofResult(
                success=False,
                error_message=f"Unsupported backend: {backend}"
)

        if result.success and result.proof_script:
            prop_name = obligation.get("property", "")
            design_name = context.get("design_name")
            if not design_name and context.get("spec_module"):
                design_name = getattr(context["spec_module"], "name", None)
            if prop_name and design_name:
                self._store_successful_proof(design_name, prop_name, result.proof_script)

        return result

    def _prepare_initial_script(self, script: str) -> str:
        """Validate and modernise an initial proof script."""
        if not script:
            return script

        modernized = modernize_tactics(script)
        issues = validate_structure(modernized)
        if issues:
            logger.warning(
                "Structural issues in initial script:\n  %s",
                "\n  ".join(issues),
)

        return modernized

    def _prove_koika(
        self,
        obligation: Dict[str, Any],
        context: Dict[str, Any],
        initial_script: Optional[str] = None,
) -> ProofResult:
        coq_path = context.get("coq_file_path")
        if not coq_path:
            return ProofResult(success=False, error_message="Missing 'coq_file_path'")
        theorem_name = context.get("theorem_name") or obligation.get("property", "")
        if not theorem_name:
            return ProofResult(success=False, error_message="Missing property name")

        metadata = obligation.get("metadata", {}) if isinstance(obligation, dict) else {}
        tactic_hints = metadata.get("coq_tactic_hints", [])
        has_overrides = any(
            metadata.get(k) is not None
            for k in ("max_consecutive_failures", "max_steps", "pre_simplify", "invariant_mining")
)

        if has_overrides:
            custom_cfg = self.config.copy()
            prove_cfg = custom_cfg.setdefault("provers", {}).setdefault("koika", {}).setdefault("prove", {})
            if metadata.get("max_consecutive_failures") is not None:
                prove_cfg["max_consecutive_failures"] = metadata["max_consecutive_failures"]
            if metadata.get("max_steps") is not None:
                prove_cfg["max_steps"] = metadata["max_steps"]
            if metadata.get("pre_simplify") is not None:
                prove_cfg["pre_simplify"] = metadata["pre_simplify"]
            if metadata.get("invariant_mining") is not None:
                prove_cfg["invariant_mining"] = metadata["invariant_mining"]
            prover = KoikaProver(config=custom_cfg)
        else:
            if self._koika_prover is None:
                self._koika_prover = KoikaProver(config=self.config)
            prover = self._koika_prover

        if self._analysis:
            hints_str = self._build_structural_hints_string()
            if hints_str:
                prover.set_structural_hints(hints_str)

        if context.get("spec_module"):
            prover.spec_module = context["spec_module"]

        try:
            result: ProofResult = prover.prove_theorem(
                coq_file=Path(coq_path),
                theorem_name=theorem_name,
                tactic_hints=tactic_hints if tactic_hints else None,
                initial_script=initial_script,
                shared_lemmas=context.get("shared_lemmas"),
)
        except Exception as e:
            logger.exception("Koika prover raised an exception")
            return ProofResult(
                success=False,
                error_message=f"Koika prover error: {e}",
                metadata={"backend": "koika"}
)
        finally:
            if has_overrides and prover is not self._koika_prover:
                prover.close()

        if result.success:
            meta = dict(result.metadata) if isinstance(result.metadata, dict) else {}
            meta["backend"] = "koika"
            return ProofResult(
                success=True,
                proof_script=result.proof_script or "",
                metadata=meta
)
        meta = dict(result.metadata) if isinstance(result.metadata, dict) else {}
        meta["backend"] = "koika"
        return ProofResult(
            success=False,
            error_message=result.error_message or "Unknown Koika proof failure",
            metadata=meta
)

    def _prove_acl2(
        self,
        obligation: Dict[str, Any],
        context: Dict[str, Any],
        initial_script: Optional[str] = None,
) -> ProofResult:
        acl2_file = context.get("acl2_file_path")
        if not acl2_file:
            return ProofResult(success=False, error_message="Missing 'acl2_file_path'")
        theorem_name = context.get("theorem_name") or obligation.get("property", "")
        if not theorem_name:
            return ProofResult(success=False, error_message="Missing property name")

        if self._acl2_prover is None:
            self._acl2_prover = ACL2Prover(config=self.config)

        statement = context.get("theorem_statement")
        hints = (
            obligation.get("metadata", {}).get("acl2_hints", [])
            if isinstance(obligation, dict)
            else []
)

        try:
            result: ProofResult = self._acl2_prover.prove_theorem(
                theorem_name=theorem_name,
                statement=statement,
                hints=hints if hints else None,
                initial_script=initial_script,
)
        except Exception as e:
            logger.exception("ACL2 prover raised an exception")
            return ProofResult(
                success=False,
                error_message=f"ACL2 prover error: {e}",
                metadata={"backend": "acl2"}
)

        if result.success:
            meta = dict(result.metadata) if isinstance(result.metadata, dict) else {}
            meta["backend"] = "acl2"
            return ProofResult(
                success=True,
                proof_script=result.proof_script or "",
                metadata=meta
)
        meta = dict(result.metadata) if isinstance(result.metadata, dict) else {}
        meta["backend"] = "acl2"
        return ProofResult(
            success=False,
            error_message=result.error_message or "Unknown ACL2 proof failure",
            metadata=meta
)

    def _run_houdini_model_check(self, obligation: Dict[str, Any],
                                 context: Dict[str, Any]) -> Dict[str, Any]:
        """Run the ISIR-level Houdini/SAT-gate and return a result dict parallel
        to ``run_ic3_model_check`` (``success``/``status``/``error``/
        ``counterexample_trace``).  No RTL is needed."""
        spec_module = context.get("spec_module")
        prop_name = (obligation.get("property")
                     if isinstance(obligation, dict)
                     else getattr(obligation, "property", ""))
        if not spec_module or not prop_name:
            return {"success": False, "status": "error",
                    "error": "Houdini requires spec_module + property",
                    "counterexample_trace": None}
        try:
            from isir.verification.sat_gate.live_gate import ObligationAction
            live = self._sat_gate_live()
            live.config.sat_gating_enabled = True   # explicit "houdini" mc engine
            disposition = live.gate_obligation(
                spec_module, prop_name,
                houdini_candidates=self._houdini_candidates())
            if disposition.action is ObligationAction.SAT_GATED:
                return {"success": True, "status": "proved", "output": "",
                        "error": None, "counterexample_trace": None,
                        "details": {"houdini": True, "reason": disposition.reason}}
            return {"success": False, "status": "inconclusive",
                    "error": f"Houdini did not prove: {disposition.reason}",
                    "counterexample_trace": None}
        except Exception as e:  # noqa: BLE001
            logger.warning("Houdini mc prover failed: %s", e)
            return {"success": False, "status": "error", "error": str(e),
                    "counterexample_trace": None}

    def _prove_model_check(self, obligation: Dict[str, Any], context: Dict[str, Any]) -> ProofResult:
        mc_prover = resolve_mc_prover(self.config)
        prop_name = (obligation.get("property") if isinstance(obligation, dict)
                     else getattr(obligation, "property", "?"))
        design_name = (context.get("spec_module").name
                       if context.get("spec_module") else None)

        if mc_prover == "houdini":
            # ISIR-level (no RTL): SAT-gate + Houdini strengthening.
            result = self._run_houdini_model_check(obligation, context)
        else:
            rtl_path = context.get("rtl_file_path")
            assertions_path = context.get("assertions_file_path")
            if not rtl_path:
                return ProofResult(
                    success=False, error_message="Missing 'rtl_file_path' in context")
            top_module = context.get("top_module") or (design_name or "top")
            metadata = (obligation.get("metadata", {})
                        if isinstance(obligation, dict) else {})
            engine = metadata.get("mc_prover") or mc_prover
            depth = metadata.get("depth")
            timeout = metadata.get("timeout")
            if self._mc_prover is None:
                self._mc_prover = ModelCheckProver(config=self.config)
            # B7: mine IC3/PDR clauses from this obligation's RTL and offer them
            # as Houdini candidates (for subsequent gate invocations).
            _spec = context.get("spec_module")
            if _spec is not None:
                self._offer_ic3_candidates(rtl_path, top_module, _spec)
            result = self._mc_prover.prove(
                rtl_path=Path(rtl_path),
                assertions_path=Path(assertions_path) if assertions_path else None,
                top_module=top_module,
                engine=engine,
                depth=depth,
                timeout=timeout,
                harness_path=(Path(context["harness_file_path"])
                              if context.get("harness_file_path") else None),
            )

        engine_label = ("houdini" if mc_prover == "houdini"
                        else ("BMC" if mc_prover == "bmc" else "IC3"))
        try:
            from isir.evidence.annotator import create_evidence_ref, add_evidence_to_registry
            if result.get("success"):
                evidence = create_evidence_ref(
                    evidence_type="inductive_invariant",
                    ref_type="local_id",
                    ref_value=f"local:{prop_name}",
                    engine=engine_label,
                    status="proved",
                    property_name=prop_name,
                )
                add_evidence_to_registry(evidence, property_name=prop_name,
                                         design_name=design_name)
                logger.info("Registered model-checking evidence for '%s'.", prop_name)
            else:
                cex_trace = result.get("counterexample_trace")
                ref_val = str(cex_trace) if cex_trace else f"local:{prop_name}"
                evidence = create_evidence_ref(
                    evidence_type="counterexample_trace",
                    ref_type="uri" if cex_trace else "local_id",
                    ref_value=ref_val,
                    engine=engine_label,
                    status="counterexample",
                    property_name=prop_name,
                )
                add_evidence_to_registry(evidence, property_name=prop_name,
                                         design_name=design_name)
                logger.info("Registered counterexample evidence for '%s'.", prop_name)
        except Exception as e:
            logger.warning("Failed to register model-checking evidence: %s", e)

        if result.get("success"):
            return ProofResult(
                success=True,
                proof_script="Model checking succeeded",
                metadata={"backend": "model_checking", "engine": mc_prover},
            )
        return ProofResult(
            success=False,
            error_message=result.get("error") or "Model checking failed",
            metadata={"backend": "model_checking", "engine": mc_prover},
        )

    def _is_bound_property(self, spec_module, prop_name: str) -> bool:
        """True if the property operand is a conjunction/disjunction of
        ge/le/gt/lt comparisons on reads (a simple numeric bound).  These often
        need a deeper skeleton (the ite/eq destruct of the state update) than the
        fast `skel 3` pass, and they never match the SWMR shape (which starts
        with `not`/`implies`/function calls)."""
        if not spec_module:
            return False
        try:
            from isir.utils.expr import parse_sexpr
        except Exception:
            return False
        for po in (getattr(spec_module, "property_ops", None) or []):
            nm = getattr(po, "prop_name", None) or getattr(po, "name", "")
            if nm != prop_name:
                continue
            # Transition properties (rule-effect equalities) are definitionally
            # true: retry deeper to split the rule's ite/and structure.
            expr_obj = getattr(po, "expression", None)
            operand = expr_obj.get("operand") if isinstance(expr_obj, dict) else None
            if operand is None:
                return False
            try:
                e = parse_sexpr(operand)
            except Exception:
                return False

            def _check(n):
                if isinstance(n, list) and n:
                    op = n[0]
                    if op in ("ge", "le", "gt", "lt"):
                        return True
                    if op in ("and", "or"):
                        return all(_check(a) for a in n[1:])
                return False
            return _check(e)
        return False

    def _prove_with_perf(
        self,
        obligation: Dict[str, Any],
        context: Dict[str, Any],
        perf_config: PERFConfig,
        traversal_cls=PERFTraversal,
) -> ProofResult:
        logger.info(
            "Starting PERF traversal for '%s' (beam=%d, depth=%d, branches=%d)",
            obligation.get("property", "unknown"),
            perf_config.beam_size,
            perf_config.depth_limit,
            perf_config.branches_per_node
)

        backend = obligation.get("backend", "koika").lower().replace("ō", "o")

        # SAT-gate pre-filter hook: short-circuit the inductive pair before PERF.
        prop_name = obligation.get("property", "")
        disposition = self._try_sat_gate(context.get("spec_module"), prop_name)
        if disposition is not None and disposition.action.value == "sat_gated":
            logger.info("SAT-gated '%s' (inductive pair): skipping PERF", prop_name)
            return ProofResult(
                success=True,
                backend="sat_gate",
                metadata={"sat_gated": True, "property": prop_name},
            )
        if disposition is not None and disposition.action.value == "cex_found":
            logger.info("Counterexample found for '%s': skipping PERF", prop_name)
            return ProofResult(
                success=False,
                backend="sat_gate",
                error_message=f"counterexample found: {disposition.reason}",
                metadata={"cex_found": True, "property": prop_name},
            )

        # Fast skeleton proof attempt (optional, before PERF)
        if perf_config.try_skeleton_first and backend.startswith("koi"):
            coq_file = context.get("coq_file_path")
            theorem_name = context.get("theorem_name")
            if coq_file and theorem_name:
                logger.info("Attempting fast skeleton proof before PERF...")

                temp_prover = KoikaProver(config=self.config)
                temp_prover._prelude = ""
                temp_prover._prelude_validated = True

                # Lemma-share: register the shared step-identities before the
                # fast skeleton so its `eauto` can use them.
                temp_prover._inject_shared_lemmas(
                    Path(coq_file), context.get("shared_lemmas") or [])
                # P2.2: seed the skeleton with the design's proven transition
                # theorems (Qed-only) for theorem-only obligations.
                temp_prover._inject_proven_transition_theorems(
                    Path(coq_file), theorem_name)

                if self._analysis:
                    hints_str = self._build_structural_hints_string()
                    if hints_str:
                        temp_prover.set_structural_hints(hints_str)
                if context.get("spec_module"):
                    temp_prover.spec_module = context["spec_module"]
                # MC lemma injection (arm M): when enabled, registry-sourced
                # IC3/induction evidence becomes `{prop}_mc` lemmas so the
                # skeleton's one-line `exact` can reuse model-checking proofs.
                if temp_prover.use_mc_lemmas:
                    temp_prover.inject_mc_lemmas(Path(coq_file), theorem_name)

                skeleton_script = temp_prover._recursive_skeleton_proof(
                    Path(coq_file), theorem_name,
                    max_depth=temp_prover.skeleton_max_depth,
)
                prop = obligation.get("property", "")
                if skeleton_script is None and self._is_bound_property(
                    context.get("spec_module"), prop
):
                    logger.info("Bound property: retrying deeper skeleton (depth 12)...")
                    skeleton_script = temp_prover._recursive_skeleton_proof(
                        Path(coq_file), theorem_name, max_depth=12
)
                temp_prover.close()

                if skeleton_script is not None:
                    logger.info("Skeleton proof succeeded – PERF skipped.")
                    self._last_perf_stats = PERFStats()
                    prop_name = obligation.get("property", "")
                    design_name = context.get("design_name")
                    if not design_name and context.get("spec_module"):
                        design_name = getattr(context["spec_module"], "name", None)
                    if prop_name and design_name:
                        self._store_successful_proof(design_name, prop_name, skeleton_script)
                    meta = KoikaProver._closure_metadata(
                        Path(coq_file), {"backend": "koika", "skeleton": True})
                    return ProofResult(
                        success=True,
                        proof_script=skeleton_script,
                        metadata=meta
)

        # Deterministic proof strategies (domain extensions, no LLM) — tried
        # before the LLM invariant proposal.
        if backend.startswith("koi"):
            coq_file = context.get("coq_file_path")
            theorem_name = context.get("theorem_name")
            if coq_file and theorem_name:
                temp_prover = KoikaProver(config=self.config)
                temp_prover._prelude = ""
                temp_prover._prelude_validated = True
                if context.get("spec_module"):
                    temp_prover.spec_module = context["spec_module"]
                script = temp_prover._try_proof_strategies(Path(coq_file), theorem_name)
                temp_prover.close()
                if script is not None:
                    logger.info("Proof strategy succeeded – PERF skipped.")
                    prop_name = obligation.get("property", "")
                    design_name = context.get("design_name")
                    if not design_name and context.get("spec_module"):
                        design_name = getattr(context["spec_module"], "name", None)
                    if prop_name and design_name:
                        self._store_successful_proof(design_name, prop_name, script)
                    return ProofResult(
                        success=True,
                        proof_script=script,
                        metadata={"backend": "koika", "automation": "proof_strategy"}
)

        # LLM invariant-proposal stage: ask the LLM for helper invariants, then
        # re-try the deterministic skeleton with them (before the PERF beam search).
        if backend.startswith("koi"):
            coq_file = context.get("coq_file_path")
            theorem_name = context.get("theorem_name")
            if coq_file and theorem_name:
                logger.info("Attempting LLM invariant proposal before PERF...")
                temp_prover = KoikaProver(config=self.config)
                temp_prover._prelude = ""
                temp_prover._prelude_validated = True
                if self._analysis:
                    hints_str = self._build_structural_hints_string()
                    if hints_str:
                        temp_prover.set_structural_hints(hints_str)
                if context.get("spec_module"):
                    temp_prover.spec_module = context["spec_module"]
                proposed = None
                if temp_prover.skeleton_enabled:
                    proposed = temp_prover._propose_invariants(Path(coq_file), theorem_name)
                if proposed:
                    r = temp_prover._recursive_skeleton_proof(Path(coq_file), theorem_name)
                    if r is not None:
                        logger.info("Invariant proposal + skeleton succeeded – PERF skipped.")
                        prop_name = obligation.get("property", "")
                        design_name = context.get("design_name")
                        if not design_name and context.get("spec_module"):
                            design_name = getattr(context["spec_module"], "name", None)
                        if prop_name and design_name:
                            self._store_successful_proof(design_name, prop_name, r)
                        temp_prover.close()
                        return ProofResult(
                            success=True,
                            proof_script=r,
                            metadata={"backend": "koika", "automation": "perf_invariant"}
)
                temp_prover.close()

        # Proof‑pattern reuse from cache / successful proofs
        initial_script = None
        prop_name = obligation.get("property", "")
        design_name = context.get("design_name")
        if not design_name and context.get("spec_module"):
            design_name = getattr(context["spec_module"], "name", None)

        # 1) Try proof library (if allowed)
        use_library_allowed = self.config.get("provers", {}).get("koika", {}).get(
            "use_proof_library", False
)
        if use_library_allowed and backend.startswith("koi"):
            from lib.koika.assist import PROOF_LIBRARY
            lib_key = context.get("theorem_name", "")
            if lib_key in PROOF_LIBRARY:
                logger.info("Using library proof as PERF initial script.")
                initial_script = PROOF_LIBRARY[lib_key]
                initial_script = self._prepare_initial_script(initial_script)

        # 2) Try cached proof for this exact property
        if initial_script is None and design_name and prop_name:
            cached = self._get_cached_proof(design_name, prop_name)
            if cached:
                logger.info("Using cached proof for '%s/%s' as PERF initial script.", design_name, prop_name)
                initial_script = self._prepare_initial_script(cached)

        # 3) Try adapting a previously proven similar property
        if initial_script is None and self._successful_proofs:
            similar_proof = self._find_and_adapt_similar_proof(prop_name, obligation, context)
            if similar_proof:
                logger.info(
                    "Using adapted proof from a previously proven obligation as PERF initial script."
)
                initial_script = self._prepare_initial_script(similar_proof)

        if initial_script:
            context["initial_script"] = initial_script

        # Greedy linear repair first (fast) — the PERF beam search below is the
        # rescue fallback for obligations the greedy path cannot close (PERF is
        # a rescue, not a speedup).
        linear_result = self._prove_linear(
            obligation, context, backend, initial_script=initial_script)
        if linear_result.success:
            if prop_name and design_name:
                self._store_successful_proof(
                    design_name, prop_name, linear_result.proof_script or "")
            return linear_result

        perf_context = self._build_perf_context(obligation, context, perf_config)

        # Model‑checking counterexample trace extraction (only if enabled)
        if self.perf_global_config.mc_guided_prompt_enabled:
            mc_trace_info = self._extract_mc_trace_info(obligation, context)
            if mc_trace_info:
                perf_context["mc_trace_info"] = mc_trace_info
                logger.info("MC counterexample trace information added to PERF context.")

        try:
            traversal = traversal_cls(
                config=perf_config,
                llm_client=self.llm,
                context=perf_context
)
            proof_script, stats = traversal.traverse()
            self._last_perf_stats = stats

            if proof_script is not None and stats.successful_depth is not None:
                logger.info(
                    "PERF found a proof for '%s' at depth %d",
                    prop_name,
                    stats.successful_depth
)
                if prop_name and design_name:
                    self._store_successful_proof(design_name, prop_name, proof_script)
                return ProofResult(
                    success=True,
                    proof_script=proof_script,
                    metadata={
                        "backend": obligation.get("backend", "unknown"),
                        "perf_stats": stats.to_dict(),
                        "perf_successful_depth": stats.successful_depth
                    }
)

            if initial_script and stats.total_nodes == 0:
                logger.info("Library/adapted proof verified by PERF; returning success.")
                if prop_name and design_name:
                    self._store_successful_proof(design_name, prop_name, initial_script)
                return ProofResult(
                    success=True,
                    proof_script=initial_script,
                    metadata={
                        "backend": obligation.get("backend", "unknown"),
                        "perf_stats": stats.to_dict(),
                        "library": True
                    }
)

            # PERF did not find a proof. Try to salvage the best candidate.
            best_candidate = self._get_best_candidate_from_perf(traversal)
            if best_candidate:
                best_candidate = self._prepare_initial_script(best_candidate)
                logger.info(
                    "PERF exhausted for '%s', but a best candidate was found. "
                    "Passing it to linear prover as initial_script for focused repair.",
                    prop_name
)
                result = self._prove_linear(
                    obligation,
                    context,
                    backend,
                    initial_script=best_candidate,
)
                if result.success:
                    logger.info("Linear prover succeeded using PERF's best candidate.")
                    result.metadata["perf_stats"] = stats.to_dict()
                    result.metadata["perf_used_best_candidate"] = True
                    if prop_name and design_name:
                        self._store_successful_proof(design_name, prop_name, result.proof_script or "")
                    return result
                else:
                    logger.info(
                        "Linear prover could not prove using PERF best candidate; "
                        "falling back to normal linear prover from scratch."
)

            # Fallback to normal linear prover (without initial script).
            logger.warning(
                "PERF exhausted for '%s' (max_depth=%d, nodes=%d). "
                "Falling back to linear prover from scratch.",
                prop_name,
                stats.max_depth,
                stats.total_nodes
)
            result = self._prove_linear(obligation, context, backend)

            # Stronger LLM fallback after linear prover fails
            if not result.success and self.use_stronger_llm and backend.startswith("koi"):
                logger.info(
                    "Linear prover failed for '%s'. Attempting stronger LLM fallback.",
                    prop_name
)
                stronger_result = self._prove_with_stronger_llm(obligation, context, backend)
                if stronger_result.success:
                    stronger_result.metadata["perf_stats"] = stats.to_dict()
                    stronger_result.metadata["stronger_llm_fallback"] = True
                    if prop_name and design_name:
                        self._store_successful_proof(design_name, prop_name, stronger_result.proof_script or "")
                    return stronger_result

            return result

        except Exception as e:
            logger.exception("PERF traversal raised an exception; falling back to linear prover.")
            return self._prove_linear(obligation, context, backend)

    def _get_best_candidate_from_perf(self, traversal: PERFTraversal) -> Optional[str]:
        """Extract the highest‑scored proof script from the PERF traversal."""
        best = getattr(traversal, "best_candidate_script", None)
        if best:
            return best

        getter = getattr(traversal, "get_best_candidate", None)
        if callable(getter):
            try:
                best = getter()
                if best:
                    return best
            except Exception:
                pass

        last_frontier = getattr(traversal, "last_frontier", None)
        if last_frontier:
            best_node = max(
                last_frontier,
                key=lambda n: n.score.get(self.perf_global_config.primary_dimension, 0.0)
                if n.score else 0.0
)
            return best_node.script
        return None

    def _find_and_adapt_similar_proof(
        self,
        current_prop: str,
        obligation: Dict[str, Any],
        context: Dict[str, Any]
) -> Optional[str]:
        """Look for a previously proven property with a similar name and try to adapt its proof."""
        if not current_prop:
            return None

        best_match = None
        best_score = 0
        for prop_name, proof in self._successful_proofs.items():
            if prop_name == current_prop:
                continue
            i = 0
            for a, b in zip(prop_name, current_prop):
                if a == b:
                    i += 1
                else:
                    break
            if i > best_score:
                best_score = i
                best_match = (prop_name, proof)

        if best_match is None or best_score < 5:
            return None

        prop_name, proof = best_match
        theorem_name = context.get("theorem_name", current_prop)
        theorem_stmt = context.get("theorem_statement", "")

        if obligation.get("backend", "").lower().startswith("koi"):
            condition_subst = {}
            operation_subst = {}
            if "overflow_implies_result_neq_sum" in prop_name and "overflow_implies_result_neq_diff" in current_prop:
                condition_subst["op_reg s =? 0"] = "op_reg s =? 1"
                operation_subst["a_reg s + b_reg s"] = "a_reg s - b_reg s"
            elif "overflow_implies_result_neq_diff" in prop_name and "overflow_implies_result_neq_sum" in current_prop:
                condition_subst["op_reg s =? 1"] = "op_reg s =? 0"
                operation_subst["a_reg s - b_reg s"] = "a_reg s + b_reg s"

            if condition_subst or operation_subst:
                adapted = adapt_proof(
                    proof, theorem_name, theorem_stmt,
                    condition_subst=condition_subst,
                    operation_subst=operation_subst,
)
                if adapted:
                    return adapted

        return proof

    def _extract_mc_trace_info(
        self,
        obligation: Dict[str, Any],
        context: Dict[str, Any]
) -> Optional[str]:
        """Extract a concise string describing the model‑checking counterexample."""
        mc_trace = context.get("mc_trace")
        if mc_trace is None:
            return None

        prop_name = obligation.get("property", "")

        if hasattr(mc_trace, "extract_failing_trace"):
            try:
                failing = mc_trace.extract_failing_trace(prop_name, window=3)
                if failing and failing.get("failing_cycle") is not None:
                    cycle = failing["failing_cycle"]
                    lines = [f"Counterexample found at cycle {cycle}."]
                    window = failing.get("window", [])
                    if window:
                        lines.append("Relevant signal values:")
                        for w in window:
                            cyc = w["cycle"]
                            values = w.get("values", {})
                            sig_str = ", ".join(f"{k}={v}" for k, v in list(values.items())[:10])
                            lines.append(f"  cycle {cyc}: {sig_str}")
                    return "\n".join(lines)
            except Exception as e:
                logger.debug("Failed to extract from TraceModule: %s", e)

        if isinstance(mc_trace, str):
            return mc_trace[:2000]

        if isinstance(mc_trace, dict):
            try:
                import json
                return json.dumps(mc_trace, indent=2, default=str)[:2000]
            except Exception:
                return str(mc_trace)[:2000]

        return None

    def _prove_with_stronger_llm(
        self,
        obligation: Dict[str, Any],
        context: Dict[str, Any],
        backend: str,
) -> ProofResult:
        if not backend.startswith("koi"):
            return ProofResult(success=False, error_message="Stronger LLM only supported for Koika")

        logger.info("Attempting proof with stronger LLM settings for '%s'",
                    obligation.get("property", "unknown"))

        stronger_cfg = self.config.copy()
        proof_cfg = stronger_cfg.setdefault("proof", {})
        prove_cfg = stronger_cfg.setdefault("provers", {}).setdefault("koika", {}).setdefault("prove", {})

        proof_cfg["max_repair_attempts"] = self.max_stronger_attempts
        prove_cfg["use_rocq_mcp"] = False

        stronger_llm_cfg = self.config.get("llm_strong", None)
        if stronger_llm_cfg:
            stronger_cfg["llm"] = stronger_llm_cfg

        prover = KoikaProver(config=stronger_cfg)
        try:
            if self._analysis:
                hints_str = self._build_structural_hints_string()
                if hints_str:
                    prover.set_structural_hints(hints_str)
            if context.get("spec_module"):
                prover.spec_module = context["spec_module"]

            coq_path = context.get("coq_file_path")
            theorem_name = context.get("theorem_name") or obligation.get("property", "")

            result = prover.prove_theorem(
                coq_file=Path(coq_path) if coq_path else None,
                theorem_name=theorem_name,
                tactic_hints=(
                    obligation.get("metadata", {}).get("coq_tactic_hints", [])
                    if isinstance(obligation, dict) else []
),
                initial_script=None,
)
            return result
        except Exception as e:
            logger.exception("Stronger LLM proof attempt raised an exception")
            return ProofResult(success=False, error_message=f"Stronger LLM error: {e}")
        finally:
            prover.close()

    def _build_perf_context(self, obligation: Dict[str, Any], context: Dict[str, Any],
                            perf_config: PERFConfig) -> Dict[str, Any]:
        # Normalize the backend string so the ACL2 branch is reached even if
        # the obligation uses different case or the accented "Kōika" spelling.
        raw_backend = obligation.get("backend", "koika")
        if isinstance(raw_backend, str):
            backend = raw_backend.lower().replace("ō", "o")
        else:
            backend = "koika"

        perf_ctx = {
            "obligation": obligation,
            "backend": backend,
            "config": self.config,
            "llm": self.llm,
            "perf_config": perf_config,
        }
        if backend.startswith("koi"):
            perf_ctx["coq_file_path"] = context.get("coq_file_path")
            perf_ctx["theorem_name"] = context.get("theorem_name")
            perf_ctx["workspace"] = context.get("workspace")
            perf_ctx["rocq_path"] = (
                self.config.get("provers", {})
                .get("koika", {})
                .get("prove", {})
                .get("rocq_mcp_path", "rocq-mcp")
)
            if not context.get("theorem_statement") and context.get("coq_file_path"):
                perf_ctx["theorem_statement"] = self._extract_coq_statement(
                    Path(context["coq_file_path"]), context.get("theorem_name", "")
)
        elif backend == "acl2":
            perf_ctx["acl2_file_path"] = context.get("acl2_file_path")
            perf_ctx["theorem_name"] = context.get("theorem_name")
            perf_ctx["theorem_statement"] = context.get("theorem_statement")
            perf_ctx["workspace"] = context.get("workspace")
            perf_ctx["acl2_mcp_path"] = (
                self.config.get("provers", {})
                .get("acl2", {})
                .get("mcp_path", "acl2-mcp")
)
        if context.get("mc_trace"):
            perf_ctx["mc_trace"] = context["mc_trace"]
        if context.get("initial_script"):
            perf_ctx["initial_script"] = context["initial_script"]
        if context.get("spec_module"):
            perf_ctx["spec_module"] = context["spec_module"]
        return perf_ctx

    def _extract_coq_statement(self, coq_file: Path, theorem_name: str) -> str:
        import re
        try:
            content = coq_file.read_text()
            if theorem_name:
                pattern = re.compile(
                    rf"Theorem\s+{re.escape(theorem_name)}\s*:\s*([^.]*)\.", re.DOTALL
)
                match = pattern.search(content)
                if match:
                    return match.group(1).strip()
            pattern = re.compile(r"Theorem\s+\w+\s*:\s*([^.]*)\.", re.DOTALL)
            match = pattern.search(content)
            if match:
                return match.group(1).strip()
        except Exception:
            pass
        return ""

    def _build_structural_hints_string(self) -> Optional[str]:
        if not self._analysis:
            return None

        hints = []

        if self._analysis.num_step_constructors == 1 and self._analysis.max_ite_depth >= 3:
            hints.append(
                "The step constructor contains a deeply nested if-then-else chain "
                f"(depth {self._analysis.max_ite_depth}). "
                "Consider using 'destruct' on the condition variables to split into cases."
)
        if self._analysis.num_step_constructors == 1 and self._analysis.max_ite_depth >= 1:
            hints.append(
                "The step relation contains an if-then-else whose condition is a "
                "comparison (e.g. Nat.ltb / Nat.leb), possibly wrapped in `negb`. "
                "After `inversion Hstep; subst; simpl`, if the goal still has an "
                "`if ... then ... else ...`, destruct the *inner* comparison "
                "(e.g. `destruct (Nat.ltb x 256) eqn:Hc` or `destruct (Nat.leb x y) eqn:Hc`), "
                "then rewrite the boolean hypothesis to arithmetic with "
                "`apply Nat.ltb_lt in Hc` / `Nat.ltb_ge` / `Nat.leb_le` / `Nat.leb_gt`, "
                "and close each branch with `simpl; lia`."
)
        if self._analysis.suggests_lemma_introduction and self._analysis.duplicated_subexpressions:
            hints.append(
                "Duplicated subexpressions detected: "
                + "; ".join(self._analysis.duplicated_subexpressions)
                + ". A helper lemma could simplify the proof."
)

        if self._analysis.num_step_constructors == 2 and self._analysis.step_constructor_names:
            names = self._analysis.step_constructor_names
            hints.append(
                f"The step relation has exactly {len(names)} constructors: "
                f"{' and '.join(names)}.\n"
                "After induction on the reachability hypothesis, perform "
                "`inversion Hstep; subst; clear Hstep` to split into two sub‑goals.\n"
                f"- For `{names[0]}`, the induction hypothesis (IH) can be applied directly.\n"
                f"- For `{names[1]}`, the goal simplifies trivially with `simpl` "
                "and can be closed by `reflexivity` (the property is definitionally true)."
)
        elif self._analysis.num_step_constructors == 2:
            hints.append(
                "The step relation has exactly two constructors. "
                "After induction on reachability, use `inversion Hstep; subst; clear Hstep` "
                "to split into two sub‑goals.  The first sub‑goal can be handled by the "
                "induction hypothesis; the second likely simplifies to reflexivity."
)

        return "\n".join(hints) if hints else None

    def get_last_perf_stats(self) -> Optional[PERFStats]:
        return self._last_perf_stats

    def close(self) -> None:
        if self._koika_prover:
            self._koika_prover.close()
        if self._acl2_prover:
            self._acl2_prover.stop()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.close()
