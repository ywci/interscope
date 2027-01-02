#!/bin/bash
set -euo pipefail

if [[ -t 1 ]]; then
    readonly BOLD=$(tput bold 2>/dev/null || echo)
    readonly RED=$(tput setaf 1 2>/dev/null || echo)
    readonly GREEN=$(tput setaf 2 2>/dev/null || echo)
    readonly YELLOW=$(tput setaf 3 2>/dev/null || echo)
    readonly BLUE=$(tput setaf 4 2>/dev/null || echo)
    readonly RESET=$(tput sgr0 2>/dev/null || echo)
else
    readonly BOLD="" RED="" GREEN="" YELLOW="" BLUE="" RESET=""
fi

log_info()    { echo "${BLUE}${BOLD}[INFO]${RESET} $*"; }
log_success() { echo "${GREEN}${BOLD}[SUCCESS]${RESET} $*"; }
log_warning() { echo "${YELLOW}${BOLD}[WARNING]${RESET} $*" >&2; }
log_error()   { echo "${RED}${BOLD}[ERROR]${RESET} $*" >&2; exit 1; }

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

if [[ -d "$SCRIPT_DIR/.venv/bin" ]]; then
    export PATH="$SCRIPT_DIR/.venv/bin:$PATH"
fi
# The installer links built binaries (ACL2's saved image, and any future
# third-party tools) under third_party/bin; put it on the PATH the same way
# so `--verify` finds them without manual setup.
if [[ -d "$SCRIPT_DIR/third_party/bin" ]]; then
    export PATH="$SCRIPT_DIR/third_party/bin:$PATH"
fi
# Load optional local secrets/overrides (e.g. DEEPSEEK_API_KEY, DEEPSEEK_API_BASE)
# from .env and shell profiles. These are needed by the LLM-dependent
# integration tests and PERF. Only non-empty values are imported, and existing
# environment variables are never overridden (so a real key in the environment
# wins over an empty `KEY=""` placeholder in `.env`).
_load_keyval_file() {
    local file="$1"
    [[ -f "$file" ]] || return 0
    local line key value
    while IFS= read -r line || [[ -n "$line" ]]; do
        line="${line#"${line%%[![:space:]]*}"}"   # ltrim
        line="${line%"${line##*[![:space:]]}"}"   # rtrim
        [[ -n "$line" && "$line" != \#* && "$line" == *"="* ]] || continue
        line="${line#export }"
        key="${line%%=*}"; value="${line#*=}"
        # Only accept a plain identifier key (skips shell control lines such as
        # `[ -x ... ] && eval "$(SHELL=...)"` found in .bashrc).
        [[ "$key" =~ ^[A-Za-z_][A-Za-z0-9_]*$ ]] || continue
        value="${value#\"}"; value="${value%\"}"
        value="${value#\'}"; value="${value%\'}"
        if [[ -n "$value" && -z "${!key:-}" && "$value" != *"\$"* ]]; then
            export "$key=$value"
        fi
    done < "$file"
}
_load_keyval_file "$HOME/.bashrc"
_load_keyval_file "$SCRIPT_DIR/.env"
for var in \
    PERF_BEAM_SIZE PERF_BRANCHES PERF_DEPTH PERF_ENABLED \
    PERF_DIMENSIONS PERF_PRIMARY_DIMENSION PERF_TEMPERATURE \
    PERF_MAX_WORKERS PERF_TIMEOUT_NODE PERF_TOURNAMENT_SIZE \
    PERF_ALWAYS_VERIFY PERF_ON_DEMAND_BACKTRACK \
    PERF_REFLECTION_QUALITY_WINDOW PERF_MIN_REFLECTION_QUALITY \
    PERF_MAX_REFLECTION_RETRIES
do
    if [[ -n "${!var:-}" ]]; then
        export "$var"
        log_info "$var overridden to ${!var}"
    fi
done

check_uv() {
    if [[ ! -x ".venv/bin/python" ]]; then
        log_error "Virtual environment not found. Please run './install.sh' first."
    fi
}

MARKER_DEF="integration: integration test"

run_unit_tests() {
    log_info "Running unit tests..."
    PYTHONPATH=src .venv/bin/python -m pytest tests/unit -v \
        -o "markers=${MARKER_DEF}" \
        -W ignore::pytest.PytestUnknownMarkWarning
}

run_integration_tests() {
    log_info "Running integration tests..."
    # Put the venv + Kōika opam switch on PATH so the integration tests can find
    # rocq-mcp/coqc/koika (they probe these via shutil.which).
    (
        eval "$(opam env 2>/dev/null)"
        export PATH="$SCRIPT_DIR/.venv/bin:$PATH"
        PYTHONPATH=src .venv/bin/python -m pytest tests/integration -v \
            -o "markers=${MARKER_DEF}" \
            -W ignore::pytest.PytestUnknownMarkWarning
    )
}

run_all_tests() {
    log_info "Running all tests..."
    (
        eval "$(opam env 2>/dev/null)"
        export PATH="$SCRIPT_DIR/.venv/bin:$PATH"
        PYTHONPATH=src .venv/bin/python -m pytest tests/unit tests/integration tests/sat_gate -v \
            -o "markers=${MARKER_DEF}" \
            -W ignore::pytest.PytestUnknownMarkWarning
    )
}

run_sat_gate_tests() {
    log_info "Running SAT-gating tests..."
    PYTHONPATH=src .venv/bin/python -m pytest tests/sat_gate -v \
        -o "markers=${MARKER_DEF}" \
        -W ignore::pytest.PytestUnknownMarkWarning
}

run_houdini_tests() {
    log_info "Running Houdini tests..."
    PYTHONPATH=src .venv/bin/python -m pytest \
        tests/sat_gate/test_houdini_assembler.py \
        tests/sat_gate/test_houdini_config.py \
        tests/sat_gate/test_houdini_hardening.py \
        tests/sat_gate/test_houdini_metrics.py \
        tests/sat_gate/test_houdini_candidate_producer.py -v \
        -o "markers=${MARKER_DEF}" \
        -W ignore::pytest.PytestUnknownMarkWarning
}

run_relative_induction_tests() {
    log_info "Running relative-induction tests..."
    PYTHONPATH=src .venv/bin/python -m pytest \
        tests/sat_gate/test_relative_induction.py -v \
        -o "markers=${MARKER_DEF}" \
        -W ignore::pytest.PytestUnknownMarkWarning
}

run_clean() {
    log_info "Cleaning generated files..."

    # Never touch third_party (built toolchains: Kōika, Kalyx, ACL2 carry
    # .vo/.pyc/etc. that must survive a clean), the venv, or build/.
    # NOTE: `-delete` implies `-depth`, which disables `-prune`; exclude by
    # path predicate instead.
    local keep=(-not -path './third_party/*' -not -path './.venv/*' -not -path './build/*')
    find . "${keep[@]}" -type f -name '*.pyc' -delete || true
    find . "${keep[@]}" -type d -name '__pycache__' -exec rm -rf {} + 2>/dev/null || true
    find . "${keep[@]}" -type d -name '.pytest_cache' -exec rm -rf {} + 2>/dev/null || true

    find . "${keep[@]}" -type f -name '_CoqProject' -delete || true
    find . "${keep[@]}" -type f -name '*.vo' -delete || true
    find . "${keep[@]}" -type f -name '*.vos' -delete || true
    find . "${keep[@]}" -type f -name '*.vok' -delete || true
    find . "${keep[@]}" -type f -name '*.glob' -delete || true
    find . "${keep[@]}" -type f -name '*.aux' -delete || true
    find . "${keep[@]}" -type f -name '.lia.cache' -delete || true
    find . "${keep[@]}" -type f -name '.nia.cache' -delete || true
    find . "${keep[@]}" -type f -name 'test.v' -delete || true
    find . "${keep[@]}" -type f -name 'test.ml' -delete || true
    find . "${keep[@]}" -type f -name 'test.mli' -delete || true

    # Simulation / formal leftovers (mirrors .gitignore)
    find . "${keep[@]}" -type f \
        \( -name '*.vcd' -o -name '*.fst' -o -name '*.vvp' \
           -o -name '*.sby' -o -name '*.sby.log' -o -name '*.sby.out' \
           -o -name '*.smt2' -o -name '*.smtc' -o -name '*.yw' \
           -o -name '*.pyo' \) -delete || true

    # Python test/lint caches
    find . "${keep[@]}" -type d \
        \( -name '.mypy_cache' -o -name '.ruff_cache' -o -name '.tox' \) \
        -exec rm -rf {} + 2>/dev/null || true
    rm -f .coverage || true
    rm -rf htmlcov/ || true

    # Patch leftovers
    find . "${keep[@]}" -type f \( -name '*.orig' -o -name '*.rej' \) -delete || true

    rm -rf build/ || true
    rm -rf .uv-cache/ || true
    rm -rf out/ obj_dir/ || true

    log_success "Cleaned generated files."
}

run_clean_all() {
    local assume_yes=0
    local include_tools=1
    while [[ $# -gt 0 ]]; do
        case "$1" in
            --yes|-y)   assume_yes=1; shift ;;
            --no-tools) include_tools=0; shift ;;
            *) log_error "Unknown option for --clean-all: $1" ;;
        esac
    done

    local targets=(".venv" ".uv-cache" "build")
    if [[ $include_tools -eq 1 ]]; then
        # Every installed toolchain + repo-local build artifact under
        # third_party (deep clean only — the routine `--clean` never touches
        # third_party).
        targets+=(
            "third_party/rocq-mcp"
            "third_party/acl2-mcp"
            "third_party/koika"
            "third_party/koika5"
            "third_party/kalyx"
            "third_party/acl2"
            "third_party/acl2-books"
            "third_party/bin"
            "third_party/.cargo-home"
            "third_party/.cargo-target"
            "third_party/.crates.toml"
            "third_party/.crates2.json"
            "third_party/.rustup"
            "third_party/rustup-init.sh"
            "third_party/mpfr"
            "third_party/mpfr-4.2.1"
            "third_party/mpfr.tar.xz"
        )
    fi

    local existing=()
    local t
    for t in "${targets[@]}"; do
        [[ -e "$SCRIPT_DIR/$t" ]] && existing+=("$t")
    done

    echo ""
    log_warning "--clean-all will remove the following paths under the repo:"
    if [[ ${#existing[@]} -eq 0 ]]; then
        echo "    (nothing to remove — repo is already clean)"
    else
        for t in "${existing[@]}"; do
            echo "    $SCRIPT_DIR/$t"
        done
    fi
    log_warning "System-installed tools are NOT removed:"
    echo "    opam switches (e.g. coq-8.18-ocaml-4.14, koika-ocaml-5.2, default), SymbiYosys,"
    echo "    Coq, uv, and any globally installed Python packages (ACL2 built into"
    echo "    third_party/acl2 IS removed by this deep clean)."
    echo "    The global uv cache (\$XDG_CACHE_HOME/uv or ~/.cache/uv) is also left"
    echo "    untouched — run 'uv cache clean' if you want to reclaim that space."
    echo ""

    if [[ ${#existing[@]} -eq 0 ]]; then
        log_info "Nothing to do."
        return 0
    fi

    if [[ $assume_yes -eq 0 && -t 0 ]]; then
        read -r -p "Proceed? [y/N] " reply
        case "$reply" in
            [yY]|[yY][eE][sS]) ;;
            *) log_info "Aborted."; return 0 ;;
        esac
    fi

    run_clean

    for t in "${targets[@]}"; do
        if [[ -e "$SCRIPT_DIR/$t" ]]; then
            rm -rf "$SCRIPT_DIR/$t"
            log_info "Removed $t"
        fi
    done

    log_success "Deep clean complete. Run './install.sh' to reinstall."
}

run_verify_examples() {
    local backend="koika_acl2_mc"
    local example_filter=""
    local pass_args=()
    local quiet=1
    while [[ $# -gt 0 ]]; do
        case "$1" in
            --backend|-b)
                backend="${2:-koika_acl2_mc}"
                shift 2
                ;;
            --example|-e)
                example_filter="${2:-}"
                shift 2
                ;;
            --debug)
                quiet=0
                pass_args+=("$1")
                shift
                ;;
            *)
                pass_args+=("$1")
                shift
                ;;
        esac
    done

    local examples=()
    local f
    for f in examples/*/*.isir; do
        [[ -f "$f" ]] || continue
        if [[ -n "$example_filter" && "$(basename "$f" .isir)" != "$example_filter" ]]; then
            continue
        fi
        examples+=("$f")
    done
    if [[ ${#examples[@]} -eq 0 ]]; then
        log_error "No .isir files found under examples/ (filter: '${example_filter:-all}')"
    fi

    local total=${#examples[@]}
    local passed=0
    local failed=0
    local failed_names=()
    local name
    local ok=0

    echo ""
    if [[ "$backend" == "all" ]]; then
        log_info "Verifying ${total} example(s) with ALL obligations (theorem proving + model checking)..."
    else
        log_info "Verifying ${total} example(s) with backend '${backend}'..."
    fi
    echo ""

    local skipped=0
    for f in "${examples[@]}"; do
        name="$(basename "$f" .isir)"
        local cmd=()
        cmd+=(env PYTHONPATH=src .venv/bin/python -m isir.cli.verify "$f")
        if [[ "$backend" != "all" ]]; then
            cmd+=(--backend "$backend")
        fi
        cmd+=("${pass_args[@]+"${pass_args[@]}"}")
        local out rc
        out=$("${cmd[@]}" 2>&1) && rc=0 || rc=$?
        if [[ $quiet -eq 0 ]]; then
            echo ""
            log_info "--- ${name} ---"
            echo "$out"
        fi
        if [[ $rc -ne 0 ]]; then
            failed=$((failed + 1))
            failed_names+=("${name}")
            echo "  ${RED}${BOLD}[FAIL]${RESET} ${name}"
        elif [[ "$out" == *"SKIPPED: no proof obligations"* ]]; then
            skipped=$((skipped + 1))
            echo "  ${YELLOW}${BOLD}[SKIP]${RESET} ${name}"
        else
            passed=$((passed + 1))
            echo "  ${GREEN}${BOLD}[PASS]${RESET} ${name}"
        fi
    done

    echo ""
    echo "${BOLD}===== Examples: ${passed} passed, ${failed} failed, ${skipped} skipped =====${RESET}"
    if [[ $failed -gt 0 ]]; then
        echo "  Failed: ${failed_names[*]}"
        return 1
    fi
    log_success "All ${total} examples passed (${skipped} skipped)."
}

run_verify_semantics() {
    log_info "Verifying ISIR Coq semantics (src/semantics/isir.v + koika/*.v)..."

    local koika_coq="$SCRIPT_DIR/third_party/koika/_build/default/coq"
    if [[ ! -d "$koika_coq" ]]; then
        log_error "Kōika Coq libraries not found at third_party/koika/_build/default/coq. Run './install.sh' first."
    fi
    command -v opam &>/dev/null || log_error "opam not found. Run './install.sh' first."

    # Resolve coqc under the opam env in a subshell so it does not leak.
    local coqc_bin
    coqc_bin="$(eval "$(opam env 2>/dev/null)" && command -v coqc 2>/dev/null || true)"
    if [[ -z "$coqc_bin" ]]; then
        log_error "coqc not found. Activate the Kōika opam switch (eval \$(opam env)) and retry."
    fi
    log_info "Using coqc: $coqc_bin"

    log_info "Compiling src/semantics/isir.v ..."
    (eval "$(opam env 2>/dev/null)" && \
        coqc -Q "$SCRIPT_DIR/src/semantics" ISIR "$SCRIPT_DIR/src/semantics/isir.v") \
        || log_error "isir.v failed to type-check"

    log_info "Compiling src/semantics/koika/koika_correspondence.v ..."
    (eval "$(opam env 2>/dev/null)" && \
        coqc -Q "$SCRIPT_DIR/src/semantics" ISIR -Q "$koika_coq" Koika \
             "$SCRIPT_DIR/src/semantics/koika/koika_correspondence.v") \
        || log_error "koika_correspondence.v failed to type-check"

    log_info "Compiling src/semantics/koika/refinement.v ..."
    (eval "$(opam env 2>/dev/null)" && \
        coqc -Q "$SCRIPT_DIR/src/semantics" ISIR -Q "$koika_coq" Koika \
             "$SCRIPT_DIR/src/semantics/koika/refinement.v") \
        || log_error "refinement.v failed to type-check"

    log_info "Compiling src/semantics/koika/refinement_proofs.v ..."
    (eval "$(opam env 2>/dev/null)" && \
        coqc -Q "$SCRIPT_DIR/src/semantics" ISIR -Q "$koika_coq" Koika \
             "$SCRIPT_DIR/src/semantics/koika/refinement_proofs.v") \
        || log_error "refinement_proofs.v failed to type-check"

    log_info "Verifying generated Coq (type-check + 0-Admitted gate)..."
    PYTHONPATH=src .venv/bin/python -m pytest \
        tests/unit/test_koika_combinational.py \
        tests/unit/test_coq_verify.py -v \
        -W ignore::pytest.PytestUnknownMarkWarning \
        || log_error "generated-Coq verification failed"
    log_success "ISIR Coq semantics type-checks (isir.v + koika/koika_correspondence.v + koika/refinement.v + koika/refinement_proofs.v) and the generated Coq passes the type-check + 0-Admitted gate."
}

run_verify_acl2() {
    log_info "Verifying ISIR -> ACL2 (books + lowering + differential + co-work + examples)..."
    PYTHONPATH=src .venv/bin/python -m pytest \
        tests/unit/test_combinational_check.py \
        tests/unit/test_acl2_semantics.py \
        tests/unit/test_acl2_refinement.py \
        tests/unit/test_isir_to_acl2.py \
        tests/unit/test_acl2_verification.py \
        tests/unit/test_acl2_combinational.py \
        tests/unit/test_verify_candidate.py \
        tests/unit/test_cowork.py -v \
        -W ignore::pytest.PytestUnknownMarkWarning \
        || log_error "ACL2 verification failed"
    log_success "ISIR -> ACL2 verification passed (books, combinational proof gate, lowering, differential, candidate RTL, koika_acl2 co-work, examples)."
}

show_help() {
    cat <<EOF
${BOLD}InterScope run.sh wrapper${RESET} – Version 0.0.3 (ISIR, batch, structured output)

${BOLD}Global options:${RESET}
  --batch [DIR]                Process all .isir files in DIR (default: current directory)
  --output-format json|text    Output format for results (default: text)
  --report-file PATH           Save aggregated report to PATH (JSON/CSV)
  --config FILE                Load additional YAML configuration overrides
  --debug                      Enable debug logging

${BOLD}Commands:${RESET}
  --test unit|integration|sat_gate|houdini|relative-induction|all   Run tests
  --verify-examples [flags]     Verify all examples/ (backend: koika_acl2_mc by default; also koika, acl2, model_checking, koika_acl2, koika_mc, acl2_mc)
  --verify-semantics            Type-check the ISIR Coq semantics
  --verify-acl2                Verify ISIR -> ACL2 (books, lowering, differential, examples)
  --refine-check <file> ...     Lowering-refinement evidence
  --validate-config             Validate config.yaml (checks for conflicts)
  --compile <file> ...          Compile an .isir file
                                 backends: direct (short-path RTL, default),
                                           koika (long-path RTL), acl2, assert,
                                           diff (short-vs-long differential)
                                 e.g. --compile f.isir --backend diff --cycles 8
  --verify <file> ...           Verify proof obligations
  --verify <file> ... --houdini-assembler [--relative-induction] [--relative-induction-memory]
                                Opt-in Houdini paths (also --houdini-mode, --houdini-kill-switch)
  --sim <file> ...              Simulate a design (compile + Verilator)
  --lift <vcd> ...              Lift VCD trace to abstract trace
  --check <trace> ...           Check properties against trace
                                (use --no-validate to skip trace schema validation)
  --query ...                   Query evidence registry
  --vcd-to-trace <vcd> ...      Convert VCD file to trace dialect (debug)
  --extract-mapping <vfile> ... Extract ISIR mapping from Verilog annotations
  --gen-spec <file|--all> ...... Generate a natural-language Markdown spec (.md); --verify / --llm-roundtrip
  --check-specs [--verify] ...... Check every example has a natural-language spec (.md); --verify also round-trip checks
  --search linear|perf|mcts ... Search strategy for --verify (PERF is the default)
  --clean                       Remove generated files (build artifacts + project uv cache)
  --clean-all [--yes] [--no-tools]
                                Also remove .venv, .uv-cache, and third_party/* clones.
                                  --yes       Skip the confirmation prompt.
                                  --no-tools  Keep third_party/* clones; remove only
                                              build artifacts, .venv, and .uv-cache.
                                System-installed tools and the global uv cache
                                (~/.cache/uv) are NEVER removed.
  --help                        Show this help
  --version                     Show version

${BOLD}Examples:${RESET}
  # Single file with JSON output
  ./run.sh --output-format json --compile examples/fifo/fifo.isir

  # Batch compile all designs in a directory, save report
  ./run.sh --batch my_designs/ --compile --output-format json --report-file compile_results.json

  # Batch verify with PERF and external config
  ./run.sh --config custom_config.yaml --batch my_designs/ --verify --perf

  # Check properties against a lifted trace (schema validation on by default)
  ./run.sh --check build/traces/lifted.yaml --spec examples/fifo/fifo.isir

  # Fast reset: drop build artifacts only
  ./run.sh --clean

  # Full reset: drop build artifacts, .venv, .uv-cache, and cloned tool repos (interactive)
  ./run.sh --clean-all

  # Non-interactive full reset (CI), keeping cloned tool repos
  ./run.sh --clean-all --yes --no-tools

${BOLD}Environment Variables (PERF overrides):${RESET}
  PERF_ENABLED=true|false              Override PERF master switch
  PERF_BEAM_SIZE=5                     Override beam size
  PERF_BRANCHES=6                      Override branches per node
  PERF_DEPTH=4                         Override depth limit
  PERF_DIMENSIONS="a,b,c"              Override dimensions (comma-separated)
  PERF_PRIMARY_DIMENSION="a"           Override primary dimension
  PERF_TEMPERATURE=0.5                 Override generation temperature
  PERF_MAX_WORKERS=8                   Override max workers
  PERF_TIMEOUT_NODE=600                Override timeout per node (seconds)
  PERF_TOURNAMENT_SIZE=3               Override tournament size
  PERF_ALWAYS_VERIFY=false             Override always verify children
  PERF_ON_DEMAND_BACKTRACK=true|false  Enable on-demand backtracking
  PERF_REFLECTION_QUALITY_WINDOW=3     Depths to wait before evaluating reflection
  PERF_MIN_REFLECTION_QUALITY=0.15     Minimum reflection quality to accept
  PERF_MAX_REFLECTION_RETRIES=2        Retry limit for alternative backtrack depths
EOF
}

case "${1:-}" in
    --test)
        check_uv
        if [[ $# -lt 2 ]]; then
            log_error "--test requires an argument (unit, integration, sat_gate, or all)"
        fi
        case "$2" in
            unit)        run_unit_tests ;;
            integration) run_integration_tests ;;
            sat_gate)    run_sat_gate_tests ;;
            houdini)     run_houdini_tests ;;
            relative-induction) run_relative_induction_tests ;;
            all)         run_all_tests ;;
            *)
                log_error "Unknown test type '$2'. Use 'unit', 'integration', 'sat_gate', 'houdini', 'relative-induction', or 'all'."
                ;;
        esac
        ;;
    --verify-examples)
        check_uv
        shift
        run_verify_examples "$@"
        ;;
    --verify-semantics)
        run_verify_semantics
        ;;
    --verify-acl2)
        check_uv
        run_verify_acl2
        ;;
    --refine-check)
        check_uv
        shift
        exec env PYTHONPATH=src .venv/bin/python -m isir.cli.refine_check "$@"
        ;;
    --validate-config)
        check_uv
        shift
        exec env PYTHONPATH=src .venv/bin/python -m isir.cli.validate_config "$@"
        ;;
    --version)
        echo "InterScope version 0.0.3"
        ;;
    --help)
        show_help
        ;;
    --clean)
        run_clean
        ;;
    --clean-all)
        shift
        run_clean_all "$@"
        ;;
    --compile|--verify|--sim|--lift|--check|--query)
        check_uv
        subcmd="${1#--}"
        shift
        exec env PYTHONPATH=src .venv/bin/python -m isir.cli."$subcmd" "$@"
        ;;
    --vcd-to-trace)
        check_uv
        shift
        exec env PYTHONPATH=src .venv/bin/python scripts/vcd_to_trace.py "$@"
        ;;
    --extract-mapping)
        check_uv
        shift
        exec env PYTHONPATH=src .venv/bin/python scripts/extract_mapping.py "$@"
        ;;
    --gen-spec)
        check_uv
        shift
        exec env PYTHONPATH=src .venv/bin/python scripts/gen_spec.py "$@"
        ;;
    --check-specs)
        shift
        exec env PYTHONPATH=src .venv/bin/python scripts/check_specs.py "$@"
        ;;
    *)
        check_uv
        exec env PYTHONPATH=src .venv/bin/python -m isir.cli.main "$@"
        ;;
esac
