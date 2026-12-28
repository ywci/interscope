# src/isir/verification/sat_gate/gate_config.py
#
# Runtime gate configuration: enable flags and the kill switch.

from dataclasses import dataclass


@dataclass
class GateConfig:
    sat_gating_enabled: bool = True
    lemma_hints_enabled: bool = False
    kill_switch: bool = False
    houdini_assembler_enabled: bool = True
    houdini_mode: str = "property_directed"
    houdini_max_rounds: int = 16
    houdini_solver_call_budget: int = 200
    houdini_target_entailment_required: bool = True
    houdini_max_candidates: int = 64
    houdini_positive_example_screen: bool = True
    houdini_use_cores: bool = True          # core-guided consecution (incremental)
    # AIG-based sat-gating: route BASE_ENTAIL/IND_STEP through an And-Inverter
    # Graph + ABC (yosys-abc) instead of the CNF bit-blast / SMT.  Opt-in,
    # default off.  ``houdini_aig_enabled`` selects AIG-based Houdini and
    # requires ``aig_backend_enabled``.
    aig_backend_enabled: bool = False
    houdini_aig_enabled: bool = False
    # Master switch for REPORT_CEX pruning (base-entail SAT + reachable CTI).
    # Default on.  Disabling downgrades both to FORWARD.
    cex_probe_enabled: bool = True
    # CTI reachability probe: resolve an IND_STEP SAT into a real counterexample
    # (REPORT_CEX) vs a spurious CTI (FORWARD).  Sub-switch of cex_probe.
    cti_probe_enabled: bool = True
    # Budgets for the memory certification paths.  A slice whose memory bits exceed the
    # budget stays on the SMT-array path; the symbolic-index abstraction caps
    # the number of tracked index terms.
    memory_cnf_max_bits: int = 1024
    ring_buffer_max_bits: int = 256
    symbolic_index_max_terms: int = 24
    cadical195_clause_limit: int = 600_000
    cadical195_hierarchical_clause_limit: int = 2_000_000
    hierarchical_memory_cnf_enabled: bool = False

    def effective_enabled(self) -> bool:
        """The gate runs only when enabled and the kill switch is not tripped."""
        return self.sat_gating_enabled and not self.kill_switch

    def trip_kill_switch(self) -> None:
        self.kill_switch = True
