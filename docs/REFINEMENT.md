# Interscope capability reports and refinement contracts

Interscope is a generic flow.  Its reports expose **capabilities**, not
evidence-level labels; a consumer may map them to its own levels.

| capability | produced by |
|---|---|
| `spec_proof` | `verify` obligations (`VerificationReport.to_dict`) |
| `lowering_differential` | `compile --backend diff` (`DiffResult`) |
| `trace_conformance` | `verify --candidate-rtl` (`CandidateConformanceResult`) |
| `refinement_contract` | `verify --refinement-contract`, `verify --candidate-rtl --refinement-miter` |

Result dictionaries carry a `capability` field with these names.

## `--refinement-contract FILE` (JSON or YAML)

Optional state-map contract:

```yaml
name: cache_swmr
state_map:
  initial: <identifier/expr for the initial-state predicate>
  step:    <identifier/expr for the step relation>
  output:  <identifier/expr for the observation>
scope: [dvalid, ddirty, dtag]        # ISIR state/output names
status: unproved | assumed | proved
proof_artifact: path/to/proof.json   # required when status == proved
signal_map: {count: count_q}          # optional: candidate RTL signal names
```

Validation is referential only: required `state_map` keys, every `scope` name
must be an ISIR state/output/input, and a `proved` claim requires an existing
proof artifact.  A bounded trace sample is not a proof.

## `--candidate-rtl FILE --refinement-miter`

Builds a refinement miter (Verilog) and checks it with sby k-induction:

- the direct-lowered spec RTL and the candidate are instantiated side by side;
- state registers are exposed through `__obs_<state>` output ports;
- an init-valued boot counter assumes reset for the first two cycles, then
  asserts equality of every state register each cycle.

`status: proved | disproved | error`.  It compares **state registers**,
**memory arrays** (each flattened into an `__obs_<mem>` observation vector)
and **rule-driven outputs** (`(write <output> ...)`); outputs no rule writes
are dead in the direct lowering and are skipped.  By default the candidate
must follow the direct lowering's state signal naming; an optional contract
`signal_map` (`{<isir state>: <candidate signal>}`) maps renamed candidate
state signals (also memory names).  The proof uses a short base-case depth
(default 5) because the miter invariant is inductive after the two-cycle
boot; this is a proof over all states/inputs (k-induction), not a bounded
trace.

## Other report fields

- `DiffResult.memory_observation`: `observed | unobserved | none`
  (`observed` when the differential compares memory, i.e. `ISIR_KOIKA_MEMORY=1`).
- `CandidateConformanceResult.memory_observation`: `observed | unobserved | none`.
- `compile` and `verify` print a **write-conflict candidates** section for states
  written by more than one rule (later rule in priority/declaration order wins);
  `compile --strict-write-conflicts` turns it into an error.
- `memory_policy` in the direct mapping: `reset_initialized` when a reset covers
  every memory, else `assume_initialized` (verify logs a warning in that case).
