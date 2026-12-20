# src/isir/utils/capability.py
#
# Capability-mode vocabulary for Interscope reports.
#
# Interscope is a generic flow: its reports expose *capabilities*, not any
# downstream evidence-level labels.  A consumer maps these to its own levels.
# 
# - spec_proof            : prove the spec's properties (theorem prover / MC)
# - lowering_differential : compare two lowerings of the same spec
# - trace_conformance     : bounded trace checking against the reference / candidate
# - refinement_contract   : state-map refinement contract validation

SPEC_PROOF = "spec_proof"
LOWERING_DIFFERENTIAL = "lowering_differential"
TRACE_CONFORMANCE = "trace_conformance"
REFINEMENT_CONTRACT = "refinement_contract"

ALL = (SPEC_PROOF, LOWERING_DIFFERENTIAL, TRACE_CONFORMANCE, REFINEMENT_CONTRACT)
