# InterScope: Leveraging ISIR for Multi‑Engine Hardware Verification

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

InterScope is the reference implementation of **ISIR** (InterScope IR), a semi‑formal specification intermediate representation for multi‑engine hardware verification. It bridges natural‑language design specifications with simulation, model checking, and theorem proving (Kōika/Coq and ACL2).

The project provides:

- A **YAML‑based specification language** (`.isir` files).
- **Unified assertion dialect** lowering to SVA, VHDL PSL, or Verilog OVL.
- **Dual proof backends** (Kōika/Coq + ACL2) with LLM‑assisted proof generation and iterative repair, plus a **co‑work backend** (`koika_acl2`) that proves hard sub‑goals concurrently in both assistants.
- **Model checking** via full‑design SMT induction (the `sat` route, default) with SymbiYosys (`sby`) as the fallback on reduced designs.
- **Trace lifting** from Verilator VCD simulations back to abstract ISIR traces.
- **Two independent ISIR→RTL lowering paths** — a self-contained *direct* (short) path and the *Kōika* (long) path — plus a **differential harness** that replays both and reports agreement, and a **reference interpreter** that cross-checks the direct path semantically.
- **Evidence registry** for tracking proven theorems, counterexamples, and coverage.
- A **user‑customisable proof library** (`src/lib/koika/assist.py`) that can be extended with new theorems.
- **PERF (Proof tree Exploration with Reflective Feedback)** – an advanced test‑time proof search that uses tree exploration, Pareto pruning, and LLM reflection to tackle hard proof obligations, with explicit integration of model‑checking counterexamples. PERF is the utilization of ISIR for proof suspension and advanced proof search.
- **SAT‑gating** – an optional bounded‑SAT pre‑filter (`--sat-gate`) that short‑circuits inductive obligations with certified UNSAT evidence (standalone DRAT via CaDiCaL + dual‑encoder agreement) and harvests CTI‑generalized lemma hints for the provers — see [SAT-Gating](#sat-gating).
- **Batch processing** of multiple `.isir` files with structured reporting for integration into evaluation pipelines.

---

## 📖 Documentation

| Document | Contents |
|----------|----------|
| [`docs/ISIR.md`](docs/ISIR.md) | ISIR language reference: syntax, semantics, dialects, and versioning. |
| [`docs/ARCH.md`](docs/ARCH.md) | Architecture overview: parser, lowering passes, verification engines, and PERF. |
| [`docs/REFINEMENT.md`](docs/REFINEMENT.md) | Capability report fields, refinement-contract validation, and the refinement miter. |
| [`conf/config.yaml`](conf/config.yaml) | User-editable configuration (LLM provider, PERF, model-checking, simulation, synthesis). |
| [`conf/schemas/isir_schema.yaml`](conf/schemas/isir_schema.yaml) | JSON Schema for `.isir` input files. |
| [`conf/schemas/trace_schema.yaml`](conf/schemas/trace_schema.yaml) | JSON Schema for abstract trace YAML produced by `isir lift`. |

---

## 🚀 Quick Start

```bash
git clone https://github.com/ywci/interscope.git
cd interscope
./install.sh
```

`install.sh` sets up a Python virtual environment (via `uv`) and attempts to install external verification tools (rocq‑mcp, ACL2, acl2‑mcp, Kōika, SymbiYosys + Z3, and iverilog for the RTL‑candidate tests). Where a package manager is blocked it falls back to source builds inside the workspace (ACL2 via SBCL, iverilog via the GNU m4 → autoconf → bison chain, all venv/`third_party`‑prefixed). If automatic installation fails, it prints clear manual instructions. The rocq interactive tools additionally need petanque (`pet`, from coq‑lsp) — see the install output.

### Installer Options

| Flag | Effect |
|------|--------|
| `--no-external` | Skip installation of external tools (rocq‑mcp, ACL2, acl2‑mcp, Kōika, Kalyx, iverilog, SymbiYosys). Only the Python venv and core Python dependencies are set up. |
| `--install-koika-switch` | Automatically create the dedicated Kōika opam switch (OCaml 4.14.2 + Coq 8.18.0). Without this flag, the installer exits with the exact `opam switch create` command to run manually. |
| `-h`, `--help` | Show the installer's own help text. |

### Installer Environment Variables

| Variable | Purpose |
|----------|---------|
| `OPAMROOT` | Redirect the opam root. Useful in containers/sandboxes where `$HOME/.opam` isn't writable. Honoured by both `install.sh` and the Kōika compiler discovery path (see [Configuration → Kōika compiler discovery](#kōika-compiler-discovery)). |
| `KOIKA_SWITCH_NAME` | Override the expected Kōika opam switch name (default: `coq-8.18-ocaml-4.14`). |
| `PYTHON` | Override the Python interpreter used to bootstrap `uv` (default: `python3`). |
| `UV_PYTHON_VERSION` | Override the Python version requested from `uv` (default: `3.12`). |
| `INSTALL_EXTERNAL` | Set to `false` to skip external tools (equivalent to `--no-external`). |
| `KOIKA_INSTALL_SWITCH` | Set to `true` to auto-create the Kōika switch (equivalent to `--install-koika-switch`). |

### After Installation: Activate the Kōika Switch

If Kōika was installed into its dedicated opam switch, activate it before running InterScope:

```bash
opam switch coq-8.18-ocaml-4.14
eval $(opam env)
```

The installer prints this reminder automatically when the switch exists.

---

## 📝 Configuration

Edit `conf/config.yaml` to set:

- LLM provider (OpenAI, Anthropic, Ollama, DeepSeek) and API keys.
- Paths to external tools (auto‑detected by default).
- Prover‑specific settings (tactic hints, proof timeout, repair attempts).
- Model‑checking parameters (`bmc_max_depth`, `ic3_max_steps`, `formal_timeout`).
- Simulation settings (cycles, Verilator path).
- **PERF settings**: beam size, branching factor, depth limit, Pareto dimensions, backtracking (including on‑demand triggers), reflection quality, repair persistence, and minimum beam size (see [PERF](#perf-proof-tree-exploration-with-reflective-feedback)).
- **Synthesis settings** (optional) for RTL quality experiments.

All paths are optional; the tool works with sensible defaults.

The `.isir` file format is validated against [`conf/schemas/isir_schema.yaml`](conf/schemas/isir_schema.yaml); abstract trace YAML is validated against [`conf/schemas/trace_schema.yaml`](conf/schemas/trace_schema.yaml).

### API Keys

API keys are resolved automatically. The precedence is:

1. An explicit `llm.api_key` value in `config.yaml`.
2. The provider‑specific environment variable, if set: `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, `DEEPSEEK_API_KEY`, or `OLLAMA_API_KEY`.
3. `None` (fine for keyless local providers like Ollama).

So you can switch `llm.provider` to `deepseek` and just export `DEEPSEEK_API_KEY` — no need to edit the file. Placeholder values such as `"not-needed"`, `""`, or `"changeme"` are ignored and fall through to the environment variable. You may also use `${VAR}` substitution, e.g. `api_key: "${DEEPSEEK_API_KEY}"`.

The `run.sh` wrapper also sources an optional `.env` file at startup (copy [`.env.example`](.env.example) to `.env`), so you can keep API keys in a local file instead of exporting them in every shell.

### Base URLs

Base URLs are resolved the same way:

1. An explicit `llm.base_url` value in `config.yaml`.
2. The provider‑specific environment variable, if set: `DEEPSEEK_API_BASE`, `OPENAI_API_BASE`, `ANTHROPIC_API_BASE`, or `OLLAMA_API_BASE`. The SDK‑native spelling (`OPENAI_BASE_URL`, `ANTHROPIC_BASE_URL`, …) is also accepted as a fallback.
3. A built‑in default for `deepseek` (`https://api.deepseek.com/v1`) and `ollama` (`http://localhost:11434/v1`).

So `DEEPSEEK_API_BASE=https://api.deepseek.com/v1 ./run.sh ...` works without editing the file. You may also use `${VAR}` substitution, e.g. `base_url: "${DEEPSEEK_API_BASE}"`.

### Kōika Compiler Discovery

The Kōika compiler is discovered in this order:

1. An explicit `koika_path` in `config.yaml`.
2. `koika` on `PATH`.
3. The repo‑local wrapper at `third_party/koika/bin/koika` (created by `install.sh`).
4. `$OPAMROOT/<KOIKA_SWITCH_NAME>/bin/koika` (default: `$HOME/.opam/coq-8.18-ocaml-4.14/bin/koika`).
5. `$OPAMROOT/default/bin/koika`.
6. `/usr/local/bin/koika`.

This ensures InterScope finds the compiler after a standard `./install.sh`, including in containers or sandboxes where `OPAMROOT` has been redirected.

---

## 🛠️ Usage

The main entry point is the `run.sh` wrapper. All commands are forwarded to the `isir` CLI. Most commands are executed via `uv run`; the test runners instead invoke `.venv/bin/python -m pytest` directly to guarantee they bind to this repo's virtualenv (rather than a parent project's).

### Global Options

| Option | Description |
|--------|-------------|
| `--batch [DIR]` | Process all `.isir` files found recursively in DIR (default: current directory). |
| `--output-format json\|text` | Output results in structured JSON or human‑readable text (default: text). |
| `--report-file <path>` | Save aggregated results to the specified file (JSON/CSV). |
| `--config <file>` | Load additional configuration from an external YAML file (deep‑merged with defaults). |
| `--debug` | Enable debug logging. |

These global options apply to all commands (`compile`, `verify`, `sim`, etc.).

### Basic Commands

| Command | Description |
|---------|-------------|
| `./run.sh --compile <file.isir>` | Compile an ISIR design to a backend. Defaults to `direct` (short-path RTL). Backends: `direct` (short-path RTL), `koika` (long-path RTL), `kalyx` (third Kōika→Calyx path via the verified [Kalyx](https://github.com/ywci/kalyx) compiler; register-only subset, fail-closed), `acl2`, `assert`, `diff` (short-vs-long differential), `diff3` (direct vs koika vs kalyx three-path lockstep differential). |
| `./run.sh --verify <file.isir>` | Run proof obligations (theorem proving **or** model checking) on the design. |
| `./run.sh --sim <file.isir>` | Compile to RTL and run Verilator simulation (produces a VCD trace). |
| `./run.sh --lift <vcd_file>` | Lift a VCD trace to an abstract ISIR trace (YAML). |
| `./run.sh --check <trace.yaml>` | Check properties against an abstract trace (schema‑validated by default). |
| `./run.sh --query ...` | Query the evidence registry (SQLite) – supports `export`, `stats`, and `filter` sub‑commands. |
| `./run.sh --test unit\|integration\|all` | Run the unit / integration / full test suites. |
| `./run.sh --verify-examples [--backend NAME] [--example NAME]` | Verify every `.isir` under `examples/` and print a pass/fail summary. Defaults to the `koika_acl2_mc` backend (which also covers pure `koika`/`acl2` obligations); `--backend all` runs every obligation (theorem proving + model checking); `--example` restricts to one design. |
| `./run.sh --verify-semantics` | Type-check the ISIR Coq semantics (`src/semantics/isir.v` + `koika/*.v`). |
| `./run.sh --verify-acl2` | Verify the ISIR to ACL2 path: books load, combinational proof gate, lowering, differential check, candidate RTL conformance, example `ld`. |
| `./run.sh --refine-check <file> ...` | Lowering-refinement evidence per item. |
| `./run.sh --validate-config` | Validate `config.yaml` (checks for conflicting settings such as PERF + proof‑library cache). |
| `./run.sh --clean` | Remove build artifacts (`build/`, `*.pyc`, Coq `.vo`/`.glob`/etc.). |
| `./run.sh --clean-all [--yes] [--no-tools]` | Remove build artifacts, `.venv/`, and cloned tool repos under `third_party/`. Prompts on a TTY unless `--yes` is passed; `--no-tools` keeps the cloned tool repos. System tools (opam switches, ACL2, SymbiYosys, Coq) are never touched. |
| `./run.sh --vcd-to-trace <vcd>` | Convert a VCD file to the trace dialect (debug helper). |
| `./run.sh --extract-mapping <vfile>` | Extract ISIR mapping from Verilog annotations. |
| `./run.sh --gen-spec <file.isir>\|--all` | Generate a natural‑language Markdown specification (`.md`) in the design's folder; `--verify` checks round‑trip behavioral equivalence, `--llm-roundtrip` regenerates the `.isir` via the configured LLM and differentially checks it (never overwriting the original). |
| `./run.sh --check-specs [--verify]` | Check every `examples/*/*.isir` has a sibling natural‑language `.md` spec (completeness gate); `--verify` additionally runs the lossless round‑trip check. Exits non‑zero if any example is missing its spec or fails. |
| `./run.sh --help` | Show the wrapper's help text. |

For compatibility, the old `--command` style is still accepted. The newer unified CLI also accepts commands without leading dashes, e.g.:

```bash
./run.sh compile examples/fifo/fifo.isir
./run.sh verify examples/fifo/fifo.isir --perf
```

**Additional flags**

- `--show-proof` : When verifying, print the complete proof script for each successful obligation.
- `--candidate-rtl <file.v>` (verify) : Check an externally generated Candidate RTL against the spec's safety properties (RTL Conformance / Mode B).
- `--no-llm` : Disable LLM assistance (use built‑in provers only) – useful for fast integration tests.
- `--assert-lang sva|vhdl|verilog_ovl` (for `--compile` with `--backend assert`): choose the target assertion language.
- `--cycles N` : Override the simulation cycle count.
- `--coverage` (sim) : Enable Verilator coverage collection and report coverage percentage.
- `--synthesize` (compile/sim) : After RTL generation, run Yosys synthesis and report area/delay/power (optional, requires Yosys).
- `--perf` : Enable PERF for this verification run.
- `--no-perf` : Disable PERF even if configured globally.
- `--perf-stats` : Print detailed PERF traversal statistics (nodes, depths, pruning, token usage, reflection quality).
- `--no-pareto` : Disable Pareto pruning (ablation).
- `--no-trace-alignment` : Disable the trace‑alignment dimension (ablation).
- `--no-reflection` : Disable reflection feedback (ablation).
- `--mc-lemmas` / `--no-mc-lemmas` (verify) : Enable/disable model-checking lemma injection (MC gating) for Koika — ablation.
- `--sat-gate` (verify) : Run the SAT-gate bounded-SAT pre-filter on inductive obligations (see [SAT-Gating](#sat-gating)).
- `--mc-route sby|sat` (verify) : Model-checking route. `sat` (default) runs SMT induction over the full design — memories included — with dual-encoder agreement on sby-compatible designs and sby fallback; `sby` checks the cuttlec-extracted RTL (unsupported ops dropped with warnings).
- `--no-cowork` (verify) : Disable the `koika_acl2` co-work dispatch, downgrading it to single-backend Koika — ablation.
- `--search linear|perf|mcts` (verify) : Choose the proof search strategy (PERF is the default; `linear` is the greedy repair prover, `mcts` the de‑coupled UCB1 search).
- `--dry-run` : Parse and validate only; do not execute provers.
- `--no-validate` (check) : Skip schema validation of the abstract trace file.

Flags `--perf`, `--no-perf`, `--perf-stats`, `--no-pareto`, `--no-trace-alignment`, `--no-reflection`, and `--dry-run` are only meaningful with `--verify`.

### Choosing a Verification Backend

| Backend           | Best for                                                                 | Limitations |
|-------------------|--------------------------------------------------------------------------|-------------|
| `model_checking`  | Boolean safety properties, complex control logic, multi‑rule designs     | No bit‑selects (`slice`) |
| `koika`           | Single‑rule designs with simple arithmetic, alignment invariants         | Deeply nested `ite`, multiple rules |
| `acl2`            | First‑order functional models; full single-cycle + temporal + liveness lowering | Deep inductive invariants/liveness are admitted with `skip-proofs` + hints and discharged by the prover |
| `koika_acl2`      | Hard inductive invariants/sub‑goals where either assistant may close the proof | Needs both the Coq and ACL2 toolchains; LLM/MCP clients should be per‑thread |

---

### The `koika_acl2` co-work backend

`koika_acl2` lowers each obligation to **both** Kōika/Coq and ACL2 and runs the two provers **concurrently**:

- **first‑wins** — the first assistant to close the sub‑goal finishes it; the other's proved `auxiliary_lemmas` are shared back;
- **shared reflection** — if both fail, their progress (sub‑goals, tactics, checkpoints) is merged and fed to the LLM reflection for a retry with a different approach.

Tags: set `backend: koika_acl2` on a proof obligation. See `src/isir/verification/cowork.py` (`run_cowork` / `merge_cowork`) and the tagged examples (`counter`, `fifo`, `riscv_ooo_cache`, `multicore_comp`, `chi_noc_multicore`, `core_comp`, `chi_multicore`, `axi4_lite`).

---

### Property kinds, the `backend` field, and proof gates

Each `proof_obligation` carries a `backend` tag that routes it to the right prover:

| Property kind | Recommended `backend` | Behaviour |
|---|---|---|
| `combinational`, `after`, `independence` | `acl2` | ground identities — ACL2 **proves** them (combinational proof gate) |
| `safety`, `invariant`, `transition` | `koika` | inductive — lowered as `reachable s -> P` + hints, admitted and discharged by the prover |
| hard inductive sub‑goals | `koika_acl2` | proved concurrently by both assistants (first‑wins) |

A **proof gate** separates three states:

- `Qed.` (Coq) / `Q.E.D` (ACL2) — **proved**;
- `Admitted.` / `skip-proofs` / `Axiom` — **assumed** (the prover must discharge it);
- a failing gate — the statement is **false**.

`--verify-semantics` enforces the **0‑`Admitted`** gate on the Coq semantics books, and `--verify-acl2` enforces the **un‑skip + prove** gate on the combinational identities. Self‑identity properties (`(= x x)`) are auto‑proved by reflexivity in both backends.

**Loop invariants** are declared under the `invariants:` key of an `.isir` file and lowered to both backends as lemmas. **Recursive functions** are lowered with a decrementing `fuel` argument so they terminate structurally; exact‑value properties use the declared `measure` (with arguments substituted) as the fuel.

---

## 🎯 PERF: Proof tree Exploration with Reflective Feedback

**PERF** is a **test‑time proof search** engine that extends the linear repair loop with a **tree‑based beam search**. PERF is the utilization of ISIR for proof suspension and advanced proof search. When a proof attempt fails, PERF:

1. Generates **multiple divergent repair attempts** from the failing script (using the LLM).
2. **Verifies each attempt** in parallel (with optional tool‑grounding).
3. **Scores candidates** using a **Pareto‑optimal front** across multiple dimensions (e.g., subgoal reduction, trace alignment, syntactic purity).
4. **Selects a beam** of the best candidates and repeats the process.

PERF is particularly effective when:

- The proof is hard and requires exploring several alternative strategies.
- A **counterexample trace** from model checking is available – PERF uses it to guide the search (`trace_alignment` dimension).
- You want to reduce the number of manual repair iterations.

**Recent improvements:**

- PERF can build a **destruct‑chain skeleton** as the root node when the obligation has a deeply nested `ite` (e.g., opcode dispatch chains). This gives the search a strong, structurally informed starting point.
- After PERF exhausts, the most promising candidate from the search is **automatically handed to the linear prover** for a final focused repair pass, instead of being discarded.
- A `min_beam_size` parameter prevents the beam from collapsing to a single node, preserving diversity.
- Light repair attempts per unique error signature are now configurable (`perf_light_repair_attempts`), making PERF's repair more persistent and closer to the linear prover's behaviour.
- Backtracking and reflection quality are now explicitly configurable (see below).

Before launching the full beam search, PERF attempts a fast **interactive skeleton proof** (structural induction + inversion) when `try_skeleton_first` is enabled (the default). This often succeeds immediately on simple safety properties. During the beam search, PERF also injects the actual Coq/ACL2 definitions into the LLM prompts, enabling more accurate proof generation.

### Enabling PERF

PERF can be enabled globally in `conf/config.yaml` under the `proof.perf` block, or per‑invocation with `--perf`:

```bash
./run.sh --verify examples/fifo/fifo.isir --perf
```

To disable PERF even if the config says otherwise, use `--no-perf`.

**Important**: PERF **disables the proof library cache** (`use_proof_library: false`). If both are enabled, the system raises a `ConfigurationError` to prevent silent bypass. You can either set `use_proof_library: false` in `config.yaml` or let the CLI override it.

### PERF Configuration Parameters

| Parameter | Description | Default |
|-----------|-------------|---------|
| `enabled` | Master switch | `false` |
| `beam_size` | Number of proof strategies to keep per depth (B) | `3` |
| `branches_per_node` | Divergent repairs per failed proof (N) | `4` |
| `depth_limit` | Maximum refinement iterations (L) | `3` |
| `dimensions` | Pareto dimensions for scoring | `["subgoal_reduction", "trace_alignment", "syntactic_purity"]` |
| `primary_dimension` | Tie‑breaker for beam selection | `"subgoal_reduction"` |
| `scoring_tournament_size` | Compare each candidate to K others | `2` |
| `generation_temperature` | LLM temperature for child generation | `0.4` |
| `always_verify_children` | Verify every child with the tool | `true` |
| `max_workers` | Parallel threads for node evaluation | `4` |
| `timeout_per_node` | Seconds per node verification | `300` |
| `trace_alignment_weight` | Weight for the MC trace dimension | `0.6` |
| `min_beam_size` | Minimum nodes to keep in the beam to prevent collapse | `2` |
| `perf_light_repair_attempts` | Light repair attempts per unique error signature | `2` |

**Backtracking settings**

| Parameter | Description | Default |
|-----------|-------------|---------|
| `backtracking.enabled` | Enable stagnation‑based backtracking | `false` |
| `backtracking.stagnation_depth` | Consecutive non‑improving depths before backtrack | `2` |
| `backtracking.max_restarts` | Maximum number of backtrack operations | `3` |
| `backtracking.max_backtrack_depth` | How many depths to go back | `2` |
| `backtracking.restore_beam_size` | Beam size after backtracking | `3` |
| `backtracking.avoid_repeated_branches` | Exclude previously selected nodes when restoring | `true` |

**On‑demand backtracking triggers**

| Parameter | Description | Default |
|-----------|-------------|---------|
| `backtracking.on_demand.enabled` | Master switch for on‑demand backtracking | `false` |
| `backtracking.on_demand.force_every` | Trigger a backtrack every N depths (0 = off) | `0` |
| `backtracking.on_demand.time_limit` | Trigger a backtrack after N seconds (0 = off) | `0.0` |
| `backtracking.on_demand.max_same_error` | Trigger a backtrack after repeated identical errors | `5` |
| `backtracking.on_demand.skip_forced_regeneration` | Avoid forced regeneration for on‑demand backtracks | `true` |

> Note: `backtracking.on_demand.enabled` is the master switch. The individual `force_every`, `time_limit`, and `max_same_error` triggers are ignored unless `enabled` is `true`.
> For designs where the same error repeats often, increasing `max_same_error` (e.g., to `15`) in `config.yaml` reduces trigger frequency.

**Reflection quality assessment**

| Parameter | Description | Default |
|-----------|-------------|---------|
| `reflection_quality_window` | Depths to wait before evaluating reflection quality | `2` |
| `min_reflection_quality` | Minimum reflection quality to accept a backtrack | `0.2` |
| `max_reflection_retries` | Retry limit for alternative backtrack depths | `2` |

You can override any of these via **environment variables** (see below) or **per‑obligation metadata** in the `.isir` file.

### Environment Variables

The following environment variables can be used to override PERF settings without editing the configuration file:

```bash
PERF_ENABLED=true|false
PERF_BEAM_SIZE=5
PERF_BRANCHES=6
PERF_DEPTH=4
PERF_DIMENSIONS="a,b,c"
PERF_PRIMARY_DIMENSION="a"
PERF_TEMPERATURE=0.5
PERF_MAX_WORKERS=8
PERF_TIMEOUT_NODE=600
PERF_TOURNAMENT_SIZE=3
PERF_ALWAYS_VERIFY=false
PERF_ON_DEMAND_BACKTRACK=true|false
PERF_REFLECTION_QUALITY_WINDOW=3
PERF_MIN_REFLECTION_QUALITY=0.15
PERF_MAX_REFLECTION_RETRIES=2
```

> **Note:** The numeric values shown above are **illustrative examples** of valid overrides, not defaults. Refer to the tables in [PERF Configuration Parameters](#perf-configuration-parameters) for actual defaults.

Example:

```bash
PERF_BEAM_SIZE=5 PERF_DEPTH=3 ./run.sh --verify examples/fifo/fifo.isir --perf
```

### PERF Statistics

To see detailed traversal statistics (nodes explored, depths reached, pruning, token usage, reflection quality), pass `--perf-stats`:

```bash
./run.sh --verify examples/fifo/fifo.isir --perf --perf-stats
```

The output includes a summary table with all key metrics, including backtrack counts, diversity usage, reflection quality history, and per‑depth breakdown.

### Integration with Model Checking

When PERF is used on an obligation that also has a model‑checking counterpart (or when a counterexample trace is available), the `trace_alignment` dimension is automatically activated. PERF uses the trace to:

- **Score** proof scripts that explicitly address the failing scenario (higher score).
- **Guide** the LLM to generate repairs that target the root cause of the violation.

This closes the loop between bounded model checking (fast but incomplete) and theorem proving (complete but slow).

---

## 🚦 SAT-Gating

SAT-gating is a bounded-SAT pre-filter that runs before the expensive LLM/prover call on inductive `always` obligations. It is enabled by default; disable it with `sat_gating_enabled: false` in `conf/config.yaml`, or opt in per run with `--sat-gate` (verify). The gate bit-blasts `BASE_ENTAIL` and `IND_STEP` queries from the ISIR model and:

- **short-circuits** obligations whose certified UNSAT pair proves the invariant inductive (`SAT_GATED`); soundness-critical UNSAT verdicts are certified by standalone DRAT proofs (CaDiCaL) plus dual-encoder agreement, and SAT-driven hard actions require a composed replay;
- **parks** obligations with heuristic evidence instead of deleting them, and resurrects parked nodes when the active tier is exhausted;
- **harvests lemma hints** from unreachable counterexamples-to-induction (CTIs) via core-driven generalization, screens them with a cheap pre-check, and routes them to the provers with provenance and usage tracking;
- **caches** certified results, SAT queries, and hints across epochs, and always reports the coverage/firing-rate metrics pair to catch silent no-ops.

On the bundled example corpus the gate short-circuits the inductive obligations it resolves. `tests/sat_gate/` exercises the machinery without an LLM:

**Configuration.** Enable per run with `--sat-gate` (verify) or globally in `conf/config.yaml`:

```yaml
sat_gating_enabled: true          # master switch
sat_gating:
  cex_probe: { enabled: true }    # prune a real counterexample (skip the prover)
  cti_probe: { enabled: true }    # resolve a non-inductive step via the CTI reachability probe
  houdini: { assembler: { enabled: true, mode: property_directed } }   # Houdini assembler (property_directed | classic_largest)
  aig_backend: { enabled: false }            # opt-in AIG solve backend
```

**Generic flow and tunables.** The gate path is design-agnostic: no design or
property names are special-cased. For a memory-bearing invariant the gate walks
a fixed ladder — small-memory CNF (memory bits ≤ `memory_cnf_max_bits`) →
ring-buffer template candidates (≤ `ring_buffer_max_bits`) → SMT induction with
generic strengthening candidates → symbolic-index (representative-cell)
abstraction capped at `symbolic_index_max_terms` tracked index terms, whose
small CNF is T3-certified. T3 proofs use CaDiCaL 1.9.5 when the CNF has
≤ `cadical195_clause_limit` clauses (1.0.3 above; env override
`ISIR_CADICAL195_CLAUSE_LIMIT`). These budgets are fields of `GateConfig`
(`isir.verification.sat_gate.gate_config`).  For a design that mixes small and
huge memories, `hierarchical_memory_cnf_enabled: true` composes the two layers:
the small memories are bit-blasted (`memory_cnf`), the big ones symbolic-indexed. A corpus can be run in parallel with
`scripts/gate_parallel.py --jobs N` (for externally loaded specs:
`--external-loader --loader-path DIR` or `$ISIR_SPEC_LOADER_PATH`); keep N
small for memory-heavy specs.

**Property-directed Houdini and quantified induction.** The Houdini assembler
runs in `mode: property_directed` by default (see the YAML above): it greedily
drops candidate lemmas relative to the target until the surviving set is
inductive, and for non-inductive targets it falls back to a wider template-atom
pool and then an IC3/PDR-mined candidate pool. For a property whose *check
inputs* (e.g. `chk_i`/`chk_h` that appear in the property but not the
transition) make the QF-ABV free-variable induction step look non-inductive, the
`quantified_induction` module
(`isir.verification.sat_gate.quantified_induction`) checks the correct
∀-quantified step by Skolemizing the conclusion and instantiating the
∀-antecedents at the transition's written indices; this closes the
`axi_llc_evict_ownership` ownership invariants that the plain step cannot.

**Measurements.** The gate reports its metrics on every run whenever it is enabled — there is no separate toggle; the counters are always computed and printed in the `--verify` SAT-gate log line:

- `coverage` — gate-able / eligible obligations;
- `firing rate` — gate invocations / gate-able;
- `handled` + `resolution rate` — obligations resolved (sat-gated + counterexample-pruned) / eligible;
- `counterexample-pruned (base, cti)` — the base-entail vs reachable-CTI split.

To stop reporting them, disable the gate (`sat_gating_enabled: false`).

```bash
./run.sh --test sat_gate
```

---

## 📦 Batch Processing and Structured Output

For running experiments over multiple designs, InterScope supports batch mode and structured JSON output.

```bash
# Batch compile all designs in a directory, output JSON
./run.sh --batch my_designs/ --compile --output-format json --report-file compile_results.json
```

Individual commands can also produce JSON output without batch mode:

```bash
./run.sh --compile examples/fifo/fifo.isir --output-format json
./run.sh --verify examples/fifo/fifo.isir --backend koika --output-format json
./run.sh --sim examples/fifo/fifo.isir --cycles 100 --output-format json
```

The JSON output for each command follows a standardised schema defined in `src/isir/utils/result_types.py`. Aggregated batch reports include summary statistics and can be exported to CSV as well.

---

## 🗂️ Evidence Registry Enhancements

The evidence registry (`isir query`) now supports additional sub‑commands for exporting and analyzing verification results:

```bash
# Export all evidence to JSON
./run.sh --query export results.json

# Show summary statistics
./run.sh --query stats

# Filter evidence by design and status
./run.sh --query filter --design fifo --status proved
```

The registry schema has been extended to record `design_name`, `iterations`, and `llm_used` for better provenance tracking.

---

## 🏗️ RTL Synthesis (Optional)

For RTL quality experiments, InterScope integrates Yosys synthesis:

```bash
# Generate RTL and run Yosys synthesis to obtain area/delay metrics
./run.sh --compile examples/fifo/fifo.isir --synthesize
./run.sh --sim examples/fifo/fifo.isir --synthesize
```

The synthesis results (area, cell count, delay) are included in the structured output and can be saved with `--report-file`.

---

## ⚙️ RTL Generation Paths and Differential Verification

InterScope ships two independent ISIR→RTL lowerings plus a differential harness that replays both against identical stimulus and reports agreement.

| Path | Command | What it produces |
|------|---------|------------------|
| **Short path** (direct) | `./run.sh --compile <f.isir>` (default) or `--backend direct` | Self-contained ISIR→RTL lowering (`rtl_direct/<design>_direct.v` + source mapping). No Coq/Kōika toolchain required. |
| **Long path** (Kōika) | `./run.sh --compile <f.isir> --backend koika` | ISIR→Kōika→RTL (`rtl/<design>.v`): a Coq verification model synthesized to RTL. |
| **Differential** | `./run.sh --compile <f.isir> --backend diff` | Generates both paths and compares their state traces cycle-by-cycle. |

```bash
# Short path (default)
./run.sh --compile examples/counter/counter.isir

# Long path (Kōika)
./run.sh --compile examples/counter/counter.isir --backend koika

# Differential: short vs long, 8 cycles, seeded stimulus
./run.sh --compile examples/saturating_adder/saturating_adder.isir --backend diff --cycles 8 --seed 1
```

The differential classifies each design as:

- `agreed_long_short` — both paths produce identical state traces.
- `long_path_unsupported` — the design uses `slice`/`mul`/`div`/`mod`/`mem_*`, which the Kōika long path cannot lower (a clean skip, not a failure).
- `divergent_long_short` — a genuine semantic divergence.
- `error` — a path failed to generate or compile.

The direct path is additionally cross-checked against a Python **reference interpreter** (`src/isir/verification/reference_semantics.py` via `src/isir/lowering/verify_direct.py`) that evaluates the ISIR expression semantics directly. All example designs agree (`verify_direct`).

---

## 💡 Examples

### Quick Verification of All Bundled Examples

```bash
# Verify every examples/*/*.isir with the default (koika_acl2_mc) backend
./run.sh --verify-examples

# Same, but with the model-checking backend
./run.sh --verify-examples --backend model_checking

# Show full per-example output instead of a one-line PASS/FAIL
./run.sh --verify-examples --debug
```

### FIFO Design (Kōika + ACL2 + Simulation)

```bash
cd examples/fifo
../../run.sh --compile fifo.isir
../../run.sh --verify fifo.isir --backend koika
../../run.sh --verify fifo.isir --backend acl2
../../run.sh --sim fifo.isir --cycles 100
../../run.sh --lift build/traces/fifo.vcd --spec fifo.isir
../../run.sh --check build/traces/lifted.yaml --spec fifo.isir
```

### Batch Compilation and Verification for a Directory

```bash
# Compile all designs in a directory
../../run.sh --batch my_designs/ --compile --output-format json

# Verify with PERF, disable Pareto pruning (ablation study)
../../run.sh --batch my_designs/ --verify --backend koika --perf --no-pareto --output-format json --report-file ablation_no_pareto.json
```

### Model Checking

```bash
./run.sh --verify examples/fifo/fifo.isir --backend model_checking
```

### Assertion Generation (standalone)

```bash
./run.sh --compile examples/fifo/fifo.isir --backend assert --assert-lang sva
./run.sh --compile examples/fifo/fifo.isir --backend assert --assert-lang vhdl
./run.sh --compile examples/fifo/fifo.isir --backend assert --assert-lang verilog_ovl
```

The generated assertion files are placed in `build/<design>/assertions/`.

The SVA backend emits **Yosys‑compatible procedural assertions** and uses **non‑ANSI style port declarations** to avoid syntax errors in SymbiYosys.

### Trace Lifting and Checking

```bash
# Lift a VCD trace produced by simulation
./run.sh --lift build/traces/fifo.vcd --spec examples/fifo/fifo.isir

# Check properties against the lifted trace (schema-validated by default)
./run.sh --check build/traces/lifted.yaml --spec examples/fifo/fifo.isir

# Skip schema validation for a hand-edited trace
./run.sh --check my_trace.yaml --spec examples/fifo/fifo.isir --no-validate
```

### Testing

```bash
# Semantics type-check (Coq) and ACL2 path verification
./run.sh --verify-semantics
./run.sh --verify-acl2

# Unit tests only
./run.sh --test unit

# Integration tests only
./run.sh --test integration

# Full test suite
./run.sh --test all
```

The integration tests exercise the LLM‑assisted PERF flow and the `rocq‑mcp`/`acl2‑mcp` proof servers. They require the external tools installed by `./install.sh` and a configured LLM (see [API Keys](#api-keys)); without those, those specific tests skip rather than fail.

### Resetting the Environment

```bash
# Remove build artifacts only
./run.sh --clean

# Remove build artifacts, .venv, and cloned tool repos (interactive)
./run.sh --clean-all

# Non-interactive reset for CI, keeping cloned tool repos
./run.sh --clean-all --yes --no-tools

# Reinstall
./install.sh
```

---

## 🧰 Customising the Proof Library

You can add your own lemma proofs without modifying the core package. Simply edit **`src/lib/koika/assist.py`** and add a new entry to the `PROOF_LIBRARY` dictionary:

```python
PROOF_LIBRARY = {
    # ... existing entries ...
    "my_theorem_proved": """Proof.
  (* your Coq proof here *)
Qed.""",
}
```

The existing entries are **complete Coq proofs** (not skeletons) and are applied automatically when a theorem name matches. The prover will automatically pick up new entries the next time it runs. This makes it easy to maintain a personal library of proven properties for your own designs.

> **Note:** The proof library is disabled when PERF is enabled. See [Enabling PERF](#enabling-perf).

---

## 🧬 Evolving Specification

The *Evolving Specification* is an internal, LLM-consumable dialect layered over the spec
dialect (it does not modify `SpecModule`). It tracks a **`pending` / `verified` lifecycle**
per spec item, together with the evidence-derived **findings** that drive the next revision:

- **`EvolvingItem`** — a spec element (`rule_write`, a property, …) with `verification_status`,
  `verification_round`, optional `alternatives`/`partial_spec`/`nl_anchor`, and `findings`.
  Lifecycle rule: `pending` ⇒ no findings and no round; `verified` ⇒ a round (and may carry findings).
- **`Finding`** — an evidence-derived observation: `error_class`, `issue_attribution`
  (e.g. `specification_omission`, `translation_ambiguity`, `rtl_implementation_error`),
  `verification_mode`, `generation_action` (e.g. `re_translate`, `repair_rtl`, `add_lemma`),
  an evidence note, an optional `rtl_anchor`, and related-item / provenance links.
- **`RawEvidenceRecord`** — the evidence side (ref/hash, source, proof status, counterexample),
  which `lowering/annotation.py` turns into findings.

Key entry points (`src/isir/dialects/evolving_spec.py`, `src/isir/lowering/evolving.py`,
`src/isir/lowering/feedback.py`):

| function | purpose |
|---|---|
| `ast_to_evolving` | bridge parser-AST `Candidate`/`OneOf` uncertainty into pending items |
| `confirmed_projection` | pending → confirmed spec (bodyless functions become deferred placeholders) |
| `reset_round` | verified round *k* → pending round *k+1*, cascading through finding links |
| `assemble_prompt` | the LLM-facing prompt for the next revision round |
| `to_prompt_dict` / `to_prompt_yaml` | the prompt-dict interchange format |

The prompt dict is the intended cross-tool interchange surface:

```python
{"format_version": "1.0", "module_header": {"round": 7}, "items": [{"item": "rule_write", "findings": [...]}]}
```

Findings in the prompt are **ordered by attribution priority and capped at 3** (see
`ISSUE_ATTRIBUTION_PRIORITY` / `evict_findings`), and evidence refs/hashes are deliberately
omitted. The dialect is currently an **internal** format (no CLI flag wires it), so downstream
tools that mirror it should treat `format_version` as the drift check rather than importing the
package.

---

## 📄 License

This project is licensed under the **MIT License** – see the [LICENSE](LICENSE) file for details.
