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

_WARNED_ONCE=""

log_warning_once() {
    local key="$1"
    shift
    if [[ " $_WARNED_ONCE " != *" $key "* ]]; then
        _WARNED_ONCE="$_WARNED_ONCE $key"
        log_warning "$@"
    fi
}

SMOKE_TIMEOUT=5

safe_smoke_test() {
    local description="$1"
    shift

    if command -v timeout &>/dev/null; then
        if timeout "$SMOKE_TIMEOUT" "$@" >/dev/null 2>&1; then
            log_info "Smoke test passed: $description"
        else
            log_warning "Smoke test FAILED (or timed out): $description"
        fi
        return
    fi

    "$@" >/dev/null 2>&1 &
    local pid=$!
    local waited=0
    while kill -0 "$pid" 2>/dev/null && [[ $waited -lt $SMOKE_TIMEOUT ]]; do
        sleep 1
        waited=$((waited + 1))
    done
    if kill -0 "$pid" 2>/dev/null; then
        kill -9 "$pid" 2>/dev/null
        log_warning "Smoke test TIMED OUT after ${SMOKE_TIMEOUT}s: $description"
    else
        wait "$pid" && log_info "Smoke test passed: $description" || log_warning "Smoke test FAILED: $description"
    fi
}

_APT_UPDATE_DONE=false

safe_apt_update() {
    if $_APT_UPDATE_DONE; then
        return 0
    fi
    _APT_UPDATE_DONE=true
    if ! sudo apt-get update -qq; then
        log_warning "apt-get update failed; continuing without a refreshed package index."
        return 1
    fi
    return 0
}

PYTHON=${PYTHON:-python3}
UV_PYTHON_VERSION=${UV_PYTHON_VERSION:-3.12}
INSTALL_EXTERNAL=${INSTALL_EXTERNAL:-true}
KOIKA_INSTALL_SWITCH=${KOIKA_INSTALL_SWITCH:-false}

OPAM_ROOT="${OPAMROOT:-$HOME/.opam}"

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

if [[ "${EUID:-$(id -u)}" -eq 0 ]]; then
    log_warning_once "root" "Running as root is not recommended."
    export OPAMROOTISOK=1
fi

ensure_writable_uv_cache() {
    local cache_dir="${UV_CACHE_DIR:-$HOME/.cache/uv}"

    if mkdir -p "$cache_dir" 2>/dev/null && [[ -w "$cache_dir" ]]; then
        export UV_CACHE_DIR="$cache_dir"
        return 0
    fi

    local fallback
    for fallback in "$SCRIPT_DIR/.uv-cache" "${TMPDIR:-/tmp}/uv-cache"; do
        if mkdir -p "$fallback" 2>/dev/null && [[ -w "$fallback" ]]; then
            export UV_CACHE_DIR="$fallback"
            log_warning_once "uv-cache" "uv cache dir not writable; using $fallback instead."
            return 0
        fi
    done

    log_warning_once "uv-cache" "No writable uv cache directory found; uv may fail."
}

ensure_uv() {
    add_common_uv_paths() {
        local to_add=("$HOME/.cargo/bin" "$HOME/.local/bin")
        for dir in "${to_add[@]}"; do
            if [[ -d "$dir" && ":$PATH:" != *":$dir:"* ]]; then
                export PATH="$dir:$PATH"
            fi
        done
    }
    add_common_uv_paths
    ensure_writable_uv_cache
    if command -v uv &>/dev/null; then return 0; fi
    log_info "Installing uv..."
    command -v "$PYTHON" &>/dev/null || log_error "$PYTHON not found"

    if "$PYTHON" -m pip install --user uv >/dev/null 2>&1; then
        add_common_uv_paths
    fi

    if ! command -v uv &>/dev/null; then
        if command -v curl &>/dev/null; then
            curl -fsSL https://astral.sh/uv/install.sh | sh || true
        elif command -v wget &>/dev/null; then
            wget -qO- https://astral.sh/uv/install.sh | sh || true
        fi
        add_common_uv_paths
    fi

    command -v uv &>/dev/null || log_error "uv still not found after installation. Install manually: https://docs.astral.sh/uv/"
    log_info "uv installed: $(uv --version)"
}

setup_venv() {
    if ! uv python find "$UV_PYTHON_VERSION" &>/dev/null; then
        log_info "Python $UV_PYTHON_VERSION not found; installing with uv..."
        uv python install "$UV_PYTHON_VERSION" || \
            log_error "Failed to install Python $UV_PYTHON_VERSION"
    fi

    if [[ -d ".venv" ]]; then
        local existing_py=""
        if [[ -x ".venv/bin/python" ]]; then
            existing_py=$(.venv/bin/python -c \
                'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}")' \
                2>/dev/null || echo "")
        fi
        if [[ "$existing_py" != "$UV_PYTHON_VERSION" ]]; then
            log_warning "Existing .venv uses Python '${existing_py:-unknown}'; recreating with $UV_PYTHON_VERSION."
            rm -rf .venv
        else
            log_info "Virtual environment already exists with Python $existing_py; reusing it."
        fi
    fi

    if [[ ! -d ".venv" ]]; then
        log_info "Creating virtual environment with Python $UV_PYTHON_VERSION..."
        uv venv --python "$UV_PYTHON_VERSION" --seed || \
            log_error "Failed to create venv"
    fi

    source .venv/bin/activate
    log_info "Virtual environment activated."
}

install_python_deps() {
    log_info "Installing Python dependencies..."

    local required=(
        "pyyaml>=6.0"
        "jsonschema>=4.0"
        "click>=8.0"
        "pytest>=7.0"
        "mcp>=0.1.0,<2"
        # fastmcp 4.x needs mcp.server.request_state (only in mcp 2.x), which
        # conflicts with the mcp<2 pin above and with acl2-mcp's mcp 1.x API
        # (app.list_tools). Pin the 3.x line, which is mcp-1.x compatible, so
        # rocq-mcp and acl2-mcp both start cleanly.
        "fastmcp>=3.1,<4"
        # sat-gating: CaDiCaL + DRAT proof emission for T3 certification.
        "python-sat>=0.1.8"
    )

    local optional=(
        "openai>=1.0"
        "anthropic>=0.30"
        "requests>=2.28"
        "httpx>=0.27"
    )

    uv pip install --python "$SCRIPT_DIR/.venv/bin/python" \
        "${required[@]}" "${optional[@]}" || \
        log_error "Failed to install Python dependencies"

    log_info "Python dependencies installed."
}

install_opam() {
    if command -v opam &>/dev/null; then
        log_info "opam already installed."
        return 0
    fi

    log_info "opam not found; attempting to install opam..."

    if command -v apt-get &>/dev/null; then
        log_info "Detected apt package manager. Installing opam..."
        safe_apt_update || true
        if ! sudo apt-get install -y opam; then
            log_warning "apt-get install opam failed. Trying the official installer."
            _install_opam_via_script
        fi
    elif command -v brew &>/dev/null; then
        log_info "Detected Homebrew. Installing opam..."
        if ! brew install opam; then
            log_warning "brew install opam failed. Trying the official installer."
            _install_opam_via_script
        fi
    else
        log_warning "No known package manager found. Trying the official opam installer..."
        _install_opam_via_script
    fi

    if ! command -v opam &>/dev/null; then
        log_error "Failed to install opam. Please install opam manually and rerun this script."
    fi

    log_success "opam installed successfully."
}

_install_opam_via_script() {
    log_info "Downloading and running the official opam installer..."
    local OPAM_INSTALL_SCRIPT="https://raw.githubusercontent.com/ocaml/opam/master/shell/install.sh"
    if command -v curl &>/dev/null; then
        curl -fsSL "$OPAM_INSTALL_SCRIPT" | sh -s -- --yes
    elif command -v wget &>/dev/null; then
        wget -qO- "$OPAM_INSTALL_SCRIPT" | sh -s -- --yes
    else
        log_error "Neither curl nor wget found. Cannot download opam installer."
    fi
    export PATH="$HOME/.local/bin:/usr/local/bin:$PATH"
    export PATH="$OPAM_ROOT/bin:$PATH"
}

init_opam() {
    if [[ ! -d "$OPAM_ROOT" ]]; then
        log_info "Initialising opam..."
        if ! opam init --bare --disable-sandboxing -y; then
            log_error "opam init failed. Please run 'opam init' manually and rerun this script."
        fi
    fi

    if ! opam switch list --short | grep -q "."; then
        log_info "Creating default opam switch..."
        if opam switch create default --packages=ocaml-system --yes 2>/dev/null; then
            log_success "Default switch created with ocaml-system."
        else
            log_info "ocaml-system not available; trying ocaml-base-compiler.5.2.0..."
            if opam switch create default --packages=ocaml-base-compiler.5.2.0 --yes 2>/dev/null; then
                log_success "Default switch created with ocaml-base-compiler.5.2.0."
            else
                log_info "Trying automatic compiler selection..."
                if opam switch create default --yes 2>/dev/null; then
                    log_success "Default switch created (automatic)."
                else
                    log_error "Failed to create default opam switch. Please create one manually and rerun."
                fi
            fi
        fi
    fi

    eval "$(opam env)"
}

install_rocq_mcp() {
    if [[ "$INSTALL_EXTERNAL" != "true" ]]; then
        log_info "Skipping external tool installation (INSTALL_EXTERNAL=false)"
        return 0
    fi

    if ! command -v coqc &>/dev/null; then
        log_info "Installing Coq and coq-lsp globally (for non‑Kōika use)..."
        install_opam
        init_opam
        if ! opam install coq coq-lsp -y; then
            log_warning "Failed to install Coq/coq‑lsp globally. You may need to install them manually."
        fi
    else
        log_info "Coq already available."
    fi

    if command -v rocq-mcp &>/dev/null; then
        log_info "rocq‑mcp already installed."
        safe_smoke_test "coqc --version" coqc --version
        return 0
    fi

    log_info "Installing rocq‑mcp..."

    if ! command -v git &>/dev/null; then
        log_error "git not found. Please install git and rerun this script."
    fi

    local ROCQ_MCP_DIR="$SCRIPT_DIR/third_party/rocq-mcp"
    if [[ -d "$ROCQ_MCP_DIR" ]]; then
        log_info "rocq-mcp directory already exists. Pulling latest changes..."
        (cd "$ROCQ_MCP_DIR" && git pull) || {
            log_warning "Failed to update rocq-mcp. Using existing version."
        }
    else
        mkdir -p "$(dirname "$ROCQ_MCP_DIR")"
        git clone https://github.com/LLM4Rocq/rocq-mcp.git "$ROCQ_MCP_DIR" || {
            log_error "Failed to clone rocq-mcp. Please clone it manually and rerun."
        }
    fi

    log_info "Installing rocq-mcp from source (editable mode)..."
    if command -v uv &>/dev/null; then
        uv pip install --python "$SCRIPT_DIR/.venv/bin/python" -e "$ROCQ_MCP_DIR" || {
            log_error "uv pip install -e failed. Please install rocq-mcp manually."
        }
    else
        pip install -e "$ROCQ_MCP_DIR" || {
            log_error "pip install -e failed. Please install rocq-mcp manually."
        }
    fi
    if ! command -v pet &>/dev/null; then
        # The interactive tools (rocq_start/rocq_check/...) need petanque, the
        # `pet` binary shipped with coq-lsp.  Without it the client keeps
        # using the batch-coqc fallback, which the skeleton already closes
        # every measured property through.
        log_warning "petanque (`pet`, from coq-lsp) not found; rocq interactive tools will be unavailable. Install with: opam install coq-lsp"
    fi

    log_success "rocq‑mcp installed successfully."
    safe_smoke_test "coqc --version" coqc --version
}

install_acl2_from_source() {
    # Source-build fallback: ACL2 needs a Common Lisp (SBCL or CCL).  Bootstrap
    # with SBCL when available; the build installs `saved_acl2` into
    # third_party/acl2/bin/acl2, which run.sh/verify pick up via PATH hints.
    local ACL2_DIR="$SCRIPT_DIR/third_party/acl2"
    if command -v acl2 &>/dev/null; then
        return 0
    fi
    if ! command -v sbcl &>/dev/null; then
        log_warning "No SBCL found for the ACL2 source build. Install SBCL (or ACL2) manually."
        echo "  ACL2 installation instructions: https://www.cs.utexas.edu/users/moore/acl2/"
        return 0
    fi
    if ! command -v git &>/dev/null; then
        log_warning "No git found for the ACL2 source build. Install ACL2 manually."
        return 0
    fi

    log_info "Building ACL2 from source with SBCL (this can take 30+ minutes)..."
    if [[ ! -d "$ACL2_DIR/.git" ]]; then
        rm -rf "$ACL2_DIR"
        if ! git clone --depth 1 https://github.com/acl2/acl2.git "$ACL2_DIR"; then
            log_warning "ACL2 clone failed; trying the codeload tarball transport."
            local TARBALL="/tmp/acl2-src.tar.gz"
            if curl -sSL --max-time 600 -o "$TARBALL" \
                https://codeload.github.com/acl2/acl2/tar.gz/refs/heads/master \
                && mkdir -p "$ACL2_DIR" \
                && tar xzf "$TARBALL" -C "$ACL2_DIR" --strip-components=1; then
                log_success "ACL2 source fetched via the codeload tarball."
            else
                log_warning "ACL2 tarball fetch failed. Install ACL2 manually."
                return 0
            fi
        fi
    fi
    local make_bin
    make_bin="$(command -v gmake || command -v make)"
    local saved
    if (cd "$ACL2_DIR" && "$make_bin" LISP=sbcl -j4); then
        saved="$(cd "$ACL2_DIR" && ls saved_acl2 2>/dev/null || true)"
        if [[ -n "$saved" ]]; then
            mkdir -p "$SCRIPT_DIR/third_party/bin"
            ln -sf "$ACL2_DIR/saved_acl2" "$SCRIPT_DIR/third_party/bin/acl2"
            log_success "ACL2 built from source; linked at third_party/bin/acl2."
            # Modern ACL2 ships the community books in-repo (books/); older
            # builds need the separate community-books clone.  Either way the
            # book-dependent unit tests need arithmetic-5 to run instead of
            # skip.
            if [[ -d "$ACL2_DIR/books/arithmetic-5" ]]; then
                log_success "ACL2 community books present in-repo."
                return 0
            fi
            local BOOKS_DIR="$SCRIPT_DIR/third_party/acl2-books"
            if [[ ! -d "$BOOKS_DIR/arithmetic-5" ]]; then
                log_info "Fetching the ACL2 community books..."
                rm -rf "$BOOKS_DIR"
                if ! git clone --depth 1 https://github.com/acl2/community-books.git "$BOOKS_DIR"; then
                    log_warning "Community-books clone failed; ACL2 book-dependent tests will skip."
                else
                    log_success "ACL2 community books fetched at third_party/acl2-books."
                fi
            fi
            return 0
        fi
    fi
    log_warning "ACL2 source build failed. Install ACL2 manually."
    return 0
}

install_acl2_binary() {
    if [[ "$INSTALL_EXTERNAL" != "true" ]]; then
        return 0
    fi

    # Prebuilt-binary fallback: a prior source build linked at
    # third_party/bin/acl2 is used as-is (no network, no 30-minute rebuild).
    local PREBUILT="$SCRIPT_DIR/third_party/bin/acl2"
    if [[ -x "$PREBUILT" ]]; then
        log_success "Using prebuilt ACL2 at third_party/bin/acl2 (skipping the source build)."
        safe_smoke_test "ACL2 startup" bash -c "echo ':q' | $PREBUILT"
        return 0
    fi

    if command -v acl2 &>/dev/null; then
        log_info "ACL2 binary already installed."
        safe_smoke_test "ACL2 startup" bash -c "echo ':q' | acl2"
        return 0
    fi

    log_info "Attempting to install ACL2 binary..."
    if command -v apt-get &>/dev/null; then
        log_info "Detected apt package manager. Installing ACL2..."
        safe_apt_update || true
        if ! sudo apt-get install -y acl2; then
            log_warning "apt-get install acl2 failed. Please install manually."
            return 0
        fi
        log_success "ACL2 installed via apt."
    elif command -v brew &>/dev/null; then
        log_info "Detected Homebrew. Installing ACL2..."
        if ! brew install acl2; then
            log_warning "brew install acl2 failed; falling back to the SBCL source build."
            install_acl2_from_source
            return 0
        fi
        log_success "ACL2 installed via Homebrew."
    else
        log_warning "No package manager available for ACL2; trying an SBCL source build."
        install_acl2_from_source
        return 0
    fi

    safe_smoke_test "ACL2 startup" bash -c "echo ':q' | acl2"
}

install_acl2_mcp() {
    if [[ "$INSTALL_EXTERNAL" != "true" ]]; then
        return 0
    fi

    if command -v acl2-mcp &>/dev/null; then
        log_info "acl2-mcp already installed."
        safe_smoke_test "acl2-mcp exists" acl2-mcp --version 2>/dev/null
        return 0
    fi

    log_info "Installing acl2-mcp..."

    if ! command -v git &>/dev/null; then
        log_warning "git not found. Cannot clone acl2-mcp. Please install git and then run:"
        echo "  git clone https://github.com/septract/acl2-mcp.git"
        echo "  cd acl2-mcp && pip install -e ."
        return 0
    fi

    local ACL2_MCP_DIR="$SCRIPT_DIR/third_party/acl2-mcp"
    if [[ -d "$ACL2_MCP_DIR" ]]; then
        log_info "acl2-mcp directory already exists. Pulling latest changes..."
        (cd "$ACL2_MCP_DIR" && git pull) || {
            log_warning "Failed to update acl2-mcp. Using existing version."
        }
    else
        mkdir -p "$(dirname "$ACL2_MCP_DIR")"
        git clone https://github.com/septract/acl2-mcp.git "$ACL2_MCP_DIR" || {
            log_warning "Failed to clone acl2-mcp. Please install manually."
            return 0
        }
    fi

    log_info "Installing acl2-mcp from source (editable mode)..."
    if command -v uv &>/dev/null; then
        uv pip install --python "$SCRIPT_DIR/.venv/bin/python" -e "$ACL2_MCP_DIR" || {
            log_warning "uv pip install -e failed. Trying pip..."
            pip install -e "$ACL2_MCP_DIR" || {
                log_warning "pip install -e failed. Please install manually."
                return 0
            }
        }
    else
        pip install -e "$ACL2_MCP_DIR" || {
            log_warning "pip install -e failed. Please install manually."
            return 0
        }
    fi

    log_success "acl2-mcp installed successfully."
    safe_smoke_test "acl2-mcp exists" acl2-mcp --version 2>/dev/null
}

KOIKA_REQUIRED_COQ_VERSION="8.18.0"
KOIKA_REQUIRED_OCAML_VERSION="4.14.2"
KOIKA_SWITCH_NAME="coq-8.18-ocaml-4.14"

# ocamlopt 4.14.2's GADT codegen stack-overflows on large extracted designs
# (e.g. cn04's ~1.2 MB `sel` write), while OCaml 5.x compiles them.  The Coq
# library must stay on Coq 8.18 / OCaml 4.14, so the cuttlec (Kōika's OCaml
# compiler) is built in a SECOND switch against OCaml 5.x, from a scratch copy
# that reuses the Coq-extracted cuttlebone/extr.ml.
KOIKA5_REQUIRED_OCAML_VERSION="5.2.0"
KOIKA5_SWITCH_NAME="koika-ocaml-5.2"
KOIKA5_DIR="$SCRIPT_DIR/third_party/koika5"

check_koika_environment() {
    if opam switch list --short 2>/dev/null | grep -q "^${KOIKA_SWITCH_NAME}$"; then
        opam switch "$KOIKA_SWITCH_NAME" >/dev/null 2>&1
        eval "$(opam env)" 2>/dev/null

        local existing_coq
        existing_coq=$(coqc --version 2>/dev/null \
            | sed -nE 's/.*version ([0-9]+\.[0-9]+).*/\1/p' | head -1)
        existing_coq=${existing_coq:-0}

        if [[ "$existing_coq" == "${KOIKA_REQUIRED_COQ_VERSION%.*}" ]]; then
            log_info "Kōika switch '$KOIKA_SWITCH_NAME' already exists with Coq $existing_coq — reusing it."
            return 0
        fi

        log_warning "Kōika switch '$KOIKA_SWITCH_NAME' exists but has Coq $existing_coq (want $KOIKA_REQUIRED_COQ_VERSION) — fixing it."
        opam remove coq-lsp -y 2>/dev/null || true
        if ! opam install "coq=$KOIKA_REQUIRED_COQ_VERSION" -y; then
            log_warning "Failed to install Coq $KOIKA_REQUIRED_COQ_VERSION in the existing switch."
            return 1
        fi
        return 0
    fi

    local need_switch=false
    local ocaml_ver
    ocaml_ver=$(ocamlc -version 2>/dev/null || echo "0")
    local coq_ver
    coq_ver=$(coqc --version 2>/dev/null \
        | sed -nE 's/.*version ([0-9]+\.[0-9]+).*/\1/p' | head -1)
    coq_ver=${coq_ver:-0}

    if [[ "$ocaml_ver" != "$KOIKA_REQUIRED_OCAML_VERSION" ]]; then
        log_warning "OCaml version $ocaml_ver detected, but Kōika requires $KOIKA_REQUIRED_OCAML_VERSION."
        need_switch=true
    fi
    if [[ "$coq_ver" != "${KOIKA_REQUIRED_COQ_VERSION%.*}" ]]; then
        log_warning "Coq version $coq_ver detected, but Kōika requires $KOIKA_REQUIRED_COQ_VERSION."
        need_switch=true
    fi

    if ! $need_switch; then
        log_info "OCaml and Coq versions are compatible with Kōika."
        return 0
    fi

    if [[ "${KOIKA_INSTALL_SWITCH:-false}" == "true" ]]; then
        log_info "Creating dedicated opam switch '$KOIKA_SWITCH_NAME'..."
        if ! opam switch create "$KOIKA_SWITCH_NAME" \
                "ocaml-base-compiler.$KOIKA_REQUIRED_OCAML_VERSION" --yes; then
            log_warning "Failed to create opam switch for Kōika. Skipping Kōika."
            return 1
        fi
        opam switch "$KOIKA_SWITCH_NAME"
        eval "$(opam env)"
        if ! opam install "coq=$KOIKA_REQUIRED_COQ_VERSION" -y; then
            log_warning "Failed to install Coq $KOIKA_REQUIRED_COQ_VERSION. Skipping Kōika."
            return 1
        fi
        log_success "Opam switch '$KOIKA_SWITCH_NAME' is ready."
        return 0
    fi

    log_warning "Incompatible OCaml/Coq versions for Kōika. Skipping Kōika installation."
    echo ""
    echo "  To install Kōika, create a dedicated opam switch manually:"
    echo "    opam switch create $KOIKA_SWITCH_NAME ocaml-base-compiler.$KOIKA_REQUIRED_OCAML_VERSION --yes"
    echo "    opam switch $KOIKA_SWITCH_NAME"
    echo "    eval \$(opam env)"
    echo "    opam install coq=$KOIKA_REQUIRED_COQ_VERSION -y"
    echo ""
    echo "  Then rerun this installer with:  ./install.sh --install-koika-switch"
    echo ""
    return 1
}

install_iverilog() {
    if [[ "$INSTALL_EXTERNAL" != "true" ]]; then
        return 0
    fi

    if command -v iverilog &>/dev/null && command -v vvp &>/dev/null; then
        log_info "iverilog/vvp already installed."
        return 0
    fi

    local VENV="${VENV_DIR:-$SCRIPT_DIR/.venv}"

    if command -v apt-get &>/dev/null; then
        log_info "Installing iverilog via apt..."
        safe_apt_update || true
        if sudo apt-get install -y iverilog; then
            log_success "iverilog installed via apt."
            return 0
        fi
        log_warning "apt install iverilog failed; trying the source build."
    elif command -v brew &>/dev/null; then
        log_info "Installing iverilog via Homebrew..."
        if brew install icarus-verilog; then
            log_success "iverilog installed via Homebrew."
            return 0
        fi
        log_warning "brew install icarus-verilog failed; trying the source build."
    fi

    # Source build (the path exercised in this project's environment):
    # GNU m4 -> autoconf -> bison -> Icarus Verilog, all venv-prefixed so no
    # system-wide writes are needed (Apple's bison 2.3 cannot parse iverilog's
    # grammar and Apple's m4 is too old for autoconf).
    log_info "Building iverilog from source into the venv (this can take a few minutes)..."
    local TMPB="$SCRIPT_DIR/third_party/.iverilog-build"
    rm -rf "$TMPB" && mkdir -p "$TMPB"

    _iverilog_fetch() {  # name, url
        local name="$1" url="$2"
        if [[ ! -x "$VENV/bin/$name" && ! -d "$TMPB/$name" ]]; then
            curl -sSL --retry 2 --retry-delay 15 --max-time 600 -o "$TMPB/$name.tar.gz" "$url" \
                || { log_warning "Could not fetch $name ($url)."; return 1; }
            mkdir -p "$TMPB/$name" && tar xzf "$TMPB/$name.tar.gz" -C "$TMPB/$name" --strip-components=1
            rm -f "$TMPB/$name.tar.gz"
        fi
        return 0
    }

    if [[ ! -x "$VENV/bin/m4" ]]; then
        _iverilog_fetch m4 https://ftp.gnu.org/gnu/m4/m4-1.4.19.tar.gz && \
            (cd "$TMPB/m4" && ./configure --prefix="$VENV" >/dev/null 2>&1 && make -j4 >/dev/null 2>&1 && make install >/dev/null 2>&1) \
            || log_warning "GNU m4 build failed; iverilog source build aborted."
    fi
    if [[ ! -x "$VENV/bin/autoconf" && -x "$VENV/bin/m4" ]]; then
        _iverilog_fetch autoconf https://ftp.gnu.org/gnu/autoconf/autoconf-2.72.tar.gz && \
            (cd "$TMPB/autoconf" && PATH="$VENV/bin:$PATH" ./configure --prefix="$VENV" >/dev/null 2>&1 && make >/dev/null 2>&1 && make install >/dev/null 2>&1) \
            || log_warning "autoconf build failed; iverilog source build aborted."
    fi
    if [[ ! -x "$VENV/bin/bison" ]]; then
        _iverilog_fetch bison https://ftp.gnu.org/gnu/bison/bison-3.8.2.tar.gz && \
            (cd "$TMPB/bison" && ./configure --prefix="$VENV" >/dev/null 2>&1 && make -j4 >/dev/null 2>&1 && make install >/dev/null 2>&1) \
            || log_warning "GNU bison build failed; iverilog source build aborted."
    fi

    if [[ -x "$VENV/bin/bison" && -x "$VENV/bin/autoconf" ]]; then
        _iverilog_fetch iverilog https://codeload.github.com/steveicarus/iverilog/tar.gz/refs/tags/v12_0 && \
            (cd "$TMPB/iverilog" && PATH="$VENV/bin:$PATH" sh autoconf.sh >/dev/null 2>&1 && \
             ./configure --prefix="$VENV" >/dev/null 2>&1 && make -j4 >/dev/null 2>&1 && make install >/dev/null 2>&1) && \
            log_success "iverilog 12.0 built into the venv." || \
            log_warning "iverilog source build failed; the RTL-candidate tests will skip."
    else
        log_warning "Prerequisite tools unavailable; the RTL-candidate tests will skip."
    fi
}

install_koika() {
    if [[ "$INSTALL_EXTERNAL" != "true" ]]; then
        return 0
    fi

    log_info "Setting up Kōika compiler and Coq libraries..."

    if ! command -v opam &>/dev/null; then
        log_warning "opam not found. Kōika installation requires opam. Skipping Kōika."
        return 0
    fi
    eval "$(opam env)" 2>/dev/null || true

    if ! check_koika_environment; then
        log_warning "Kōika environment not available; skipping Kōika installation."
        return 0
    fi

    log_info "Installing Kōika OCaml dependencies..."
    local koika_deps=(
        "zarith" "hashcons" "core" "core_unix" "ppx_jane" "dune=3.19.0"
        "base" "stdio" "parsexp" "ppx_deriving" "ppx_compare" "ppx_hash" "ppx_sexp_conv"
    )
    if ! opam install "${koika_deps[@]}" -y; then
        log_warning "Failed to install Kōika OCaml dependencies. Skipping Kōika."
        return 0
    fi

    local KOIKA_DIR="$SCRIPT_DIR/third_party/koika"
    if [[ -d "$KOIKA_DIR" ]]; then
        log_info "Kōika directory already exists. Pulling latest changes..."
        (cd "$KOIKA_DIR" && git pull) || log_warning "Failed to update Kōika. Using existing version."
    else
        log_info "Cloning Kōika repository..."
        if ! git clone https://github.com/mit-plv/koika.git "$KOIKA_DIR"; then
            log_warning "Failed to clone Kōika. Skipping Kōika."
            return 0
        fi
    fi

    cd "$KOIKA_DIR"

    for dir in examples tests; do
        if [[ -f "$dir/dune" && ! -f "$dir/dune.inc" ]]; then
            log_info "Creating empty $dir/dune.inc to allow the build to proceed."
            touch "$dir/dune.inc"
        fi
    done

    log_info "Building Kōika OCaml targets..."
    if ! dune build ocaml/cuttlec.exe 2>&1 | tee /tmp/koika_build.log; then
        log_warning "Kōika OCaml target build failed. Dumping build log:"
        cat /tmp/koika_build.log
        cd "$SCRIPT_DIR"
        return 0
    fi

    log_info "Building Kōika Coq libraries..."
    if dune build @install 2>&1 | tee /tmp/koika_coq_build.log; then
        dune install 2>&1 | tee /tmp/koika_install.log || true
        log_success "Kōika Coq libraries built and installed."
    else
        log_warning "Kōika Coq library build failed. RTL synthesis via Coq DSL will not work."
        log_warning "Check /tmp/koika_coq_build.log for details."
    fi

    log_info "Installing coq-lsp (Coq 8.18-compatible) for interactive proofs..."
    # coq-lsp versions are tagged +<coq-version>; 0.2.3+8.18 is the newest
    # release compatible with Coq 8.18 (later releases require Coq 8.20/9.x,
    # which would be silently upgraded if we installed the unpinned `coq-lsp`).
    if ! opam install "coq-lsp.0.2.3+8.18" -y; then
        log_warning "Failed to install coq-lsp 0.2.3+8.18. Interactive proofs (skeleton/PERF) may not work."
    fi

    local BUILD_OCAML="_build/default/ocaml"
    local SITE_LIB
    SITE_LIB=$(ocamlfind printconf path 2>/dev/null || echo "")
    if [[ -z "$SITE_LIB" || ! -d "$SITE_LIB" ]]; then
        log_warning "ocamlfind not found or returned an invalid path ('$SITE_LIB'); skipping Kōika library install."
        cd "$SCRIPT_DIR"
        return 0
    fi

    local TARGET_ROOT="$SITE_LIB/koika"
    log_info "Installing Koika libraries into $TARGET_ROOT"

    rm -rf "$TARGET_ROOT" "${TARGET_ROOT}".* 2>/dev/null || true
    mkdir -p "$TARGET_ROOT"

    log_info "Copying all build artefacts..."
    find "$BUILD_OCAML" \( -name "*.cma" -o -name "*.cmi" -o -name "*.cmxa" -o -name "*.a" \) \
        -exec cp {} "$TARGET_ROOT/" \;

    log_info "Generating unified META file..."
    cat > "$TARGET_ROOT/META" <<'METAEOF'
version = "0.1"
description = "Kōika Core Compiler Libraries"
archive(byte) = "koika.cma"

package "registry" (
  version = "0.1"
  description = "koika.registry (unified sub-module payload)"
  archive(byte) = "registry.cma common.cma interop.cma frontends.cma backends.cma"
  requires = "base core core_unix stdio parsexp hashcons zarith"
)

package "common" (
  version = "0.1"
  description = "koika.common"
  archive(byte) = "common.cma"
)

package "frontends" (
  version = "0.1"
  description = "koika.frontends"
  archive(byte) = "frontends.cma"
)

package "backends" (
  version = "0.1"
  description = "koika.backends"
  archive(byte) = "backends.cma"
)

package "cuttlebone" (
  version = "0.1"
  description = "koika.cuttlebone"
  archive(byte) = "cuttlebone.cma"
)

package "interop" (
  version = "0.1"
  description = "koika.interop"
  archive(byte) = "interop.cma"
)
METAEOF

    local packages=("koika" "koika.common" "koika.registry" "koika.frontends" "koika.backends" "koika.cuttlebone" "koika.interop")
    local ALL_OK=true
    for pkg in "${packages[@]}"; do
        if ocamlfind query "$pkg" >/dev/null 2>&1; then
            log_info "  ocamlfind query $pkg -> OK"
        else
            log_warning "  ocamlfind query $pkg -> FAILED"
            ALL_OK=false
        fi
    done

    if $ALL_OK; then
        log_info "All Koika packages registered correctly."
    else
        log_warning "Some packages are missing; RTL synthesis may fail."
    fi

    local CUTTLEC_EXE="$PWD/$BUILD_OCAML/cuttlec.exe"
    if [[ -f "$CUTTLEC_EXE" ]]; then
        chmod +x "$CUTTLEC_EXE"
    else
        log_warning "cuttlec.exe not found after build; skipping Kōika wrapper setup."
        cd "$SCRIPT_DIR"
        return 0
    fi

    local WRAPPER_DIR="$KOIKA_DIR/bin"
    mkdir -p "$WRAPPER_DIR"
    cat > "$WRAPPER_DIR/koika" <<EOF
#!/bin/bash
# Prefer the OCaml 5.x cuttlec (fixes the ocamlopt GADT stack-overflow on large
# designs) when it was built; otherwise fall back to the 4.14.2 build.
KOIKA5_CUTTLEC="$KOIKA5_DIR/_build/default/ocaml/cuttlec.exe"
KOIKA5_LIB="$KOIKA5_DIR/_build/install/default/lib"
if [[ -x "\$KOIKA5_CUTTLEC" && -d "\$KOIKA5_LIB" ]]; then
    eval \$(opam env --switch="$KOIKA5_SWITCH_NAME")
    export OCAMLPATH="\${OCAMLPATH:-}:\$KOIKA5_LIB"
    exec "\$KOIKA5_CUTTLEC" "\$@"
fi
eval \$(opam env)
WRAPPER_DIR="\$(cd "\$(dirname "\$0")" && pwd)"
export OCAMLPATH="\${OCAMLPATH:-}:\$WRAPPER_DIR/../_build/install/default/lib"
exec "$CUTTLEC_EXE" "\$@"
EOF
    chmod +x "$WRAPPER_DIR/koika"

    export PATH="$WRAPPER_DIR:$PATH"
    if ! grep -q "$WRAPPER_DIR" "$HOME/.bashrc" 2>/dev/null; then
        echo "export PATH=\"$WRAPPER_DIR:\$PATH\"" >> "$HOME/.bashrc" 2>/dev/null || true
    fi

    if ! grep -q "OCAMLPATH.*_build/install/default/lib" "$HOME/.bashrc" 2>/dev/null; then
        echo "export OCAMLPATH=\"\${OCAMLPATH:-}:$KOIKA_DIR/_build/install/default/lib\"" >> "$HOME/.bashrc" 2>/dev/null || true
    fi

    log_success "Kōika compiler (cuttlec) and Coq libraries ready."
    safe_smoke_test "koika --help" koika --help

    local KOIKA_BIN="$KOIKA_DIR/bin/koika"
    log_info "Verifying Kōika Coq‑DSL pipeline with a minimal design..."
    local SMOKE_DIR
    SMOKE_DIR=$(mktemp -d)
    (
        cd "$SMOKE_DIR"
        cat > min.v <<'EOF'
Require Import Koika.Frontend.
Require Import Koika.Interop.
Require Import Koika.ExtractionSetup.

Inductive reg_t := R.
Definition Rf (_:reg_t) : type := bits_t 8.
Inductive rule_name_t := W.
Definition urules (rl:rule_name_t) : uaction reg_t empty_ext_fn_t :=
  match rl with W => {{ write0(R, |8`d42|) }} end.
Definition rules := tc_rules Rf empty_Sigma urules.
Definition init (r:reg_t) : Rf r := Bits.zero.
Definition is_ext (_:rule_name_t) := false.
Definition package := {|
  ip_koika := {| koika_reg_types := Rf; koika_reg_init := init;
                 koika_ext_fn_types := empty_Sigma; koika_rules := rules;
                 koika_rule_external := is_ext;
                 koika_scheduler := (W |> done); koika_module_name := "min" |};
  ip_sim := {| sp_ext_fn_specs := empty_ext_fn_props; sp_prelude := None |};
  ip_verilog := Build_verilog_package_t (fun x:empty_ext_fn_t => match x with end)
|}.
Definition prog := Interop.Backends.register package.
Extraction "min.ml" prog.
EOF

        eval "$(opam env)"
        local FOUND_PATH=""
        local FOUND_OPTION=""
        for path in "$KOIKA_DIR/_build/install/default/lib/coq/user-contrib" \
                    "$KOIKA_DIR/_build/default/coq" \
                    "$KOIKA_DIR/coq"; do
            for option in "-Q" "-R"; do
                if coqc "$option" "$path" Koika min.v >/tmp/koika_smoke.log 2>&1; then
                    FOUND_PATH="$path"
                    FOUND_OPTION="$option"
                    break 2
                fi
            done
        done

        if [ -z "$FOUND_PATH" ]; then
            log_warning "Coq‑DSL smoke test: coqc compilation failed."
            log_warning "Last error (see /tmp/koika_smoke.log):"
            tail -5 /tmp/koika_smoke.log
        else
            if [ -f min.ml ]; then
                touch min.mli
                mkdir -p out
                if "$KOIKA_BIN" min.ml -T verilog -o out >/tmp/koika_cuttlec.log 2>&1 \
                        && [ -n "$(ls -A out 2>/dev/null)" ]; then
                    log_success "Kōika Coq‑DSL pipeline verified successfully."
                else
                    log_warning "Coq‑DSL smoke test: cuttlec compilation failed or produced no output."
                    log_warning "See /tmp/koika_cuttlec.log"
                fi
            else
                log_warning "Coq‑DSL smoke test: OCaml extraction failed."
            fi
        fi
    )
    rm -rf "$SMOKE_DIR"

    cd "$SCRIPT_DIR"
    install_koika_ocaml5
}

install_koika_ocaml5() {
    if [[ "$INSTALL_EXTERNAL" != "true" ]]; then
        return 0
    fi
    if ! command -v opam &>/dev/null; then
        return 0
    fi

    log_info "Setting up Kōika cuttlec on OCaml $KOIKA5_REQUIRED_OCAML_VERSION (fixes the ocamlopt GADT stack-overflow)..."

    # 1. Create the OCaml 5.x switch if it does not already exist.
    if ! opam switch list --short 2>/dev/null | grep -q "^${KOIKA5_SWITCH_NAME}$"; then
        log_info "Creating opam switch '$KOIKA5_SWITCH_NAME' (OCaml $KOIKA5_REQUIRED_OCAML_VERSION)..."
        if ! opam switch create "$KOIKA5_SWITCH_NAME" \
                "ocaml-base-compiler.$KOIKA5_REQUIRED_OCAML_VERSION" --yes; then
            log_warning "Failed to create the OCaml 5.x switch; Kōika cuttlec stays on 4.14.2 (large designs may overflow)."
            return 0
        fi
    fi

    # 2. Install the Jane Street deps (pinned to v0.16.x, the same line the
    #    4.14 Kōika build uses; newer lines can change the Kōika-facing API).
    log_info "Installing Kōika OCaml dependencies in switch '$KOIKA5_SWITCH_NAME'..."
    local koika5_deps=(
        "zarith.1.14" "hashcons.1.4.0" "core.v0.16.2" "core_unix.v0.16.0"
        "ppx_jane.v0.16.0" "dune.3.19.0" "base.v0.16.5" "stdio.v0.16.0"
        "parsexp.v0.16.0"
    )
    if ! opam install --switch "$KOIKA5_SWITCH_NAME" "${koika5_deps[@]}" -y; then
        log_warning "Failed to install Kōika OCaml deps in the 5.x switch; keeping the 4.14.2 cuttlec."
        return 0
    fi

    # 3. Reuse the Coq-extracted cuttlebone/extr.ml (the only OCaml module that
    #    comes from Coq), so the OCaml part builds without coqc (which stays on
    #    the 4.14 switch).
    local KOIKA_DIR="$SCRIPT_DIR/third_party/koika"
    local extr_ml="$KOIKA_DIR/_build/default/ocaml/cuttlebone/extr.ml"
    local extr_mli="$KOIKA_DIR/_build/default/ocaml/cuttlebone/extr.mli"
    if [[ ! -f "$extr_ml" || ! -f "$extr_mli" ]]; then
        log_warning "Pre-extracted cuttlebone/extr.ml not found; skipping the OCaml 5.x cuttlec."
        return 0
    fi

    log_info "Preparing scratch Kōika copy at '$KOIKA5_DIR'..."
    rm -rf "$KOIKA5_DIR"
    mkdir -p "$KOIKA5_DIR"
    if ! (cd "$KOIKA_DIR" && tar --exclude=_build --exclude=.git -cf - .) \
            | (cd "$KOIKA5_DIR" && tar -xf -); then
        log_warning "Failed to copy the Kōika source; skipping the OCaml 5.x cuttlec."
        return 0
    fi
    cp "$extr_ml" "$KOIKA5_DIR/ocaml/cuttlebone/extr.ml"
    cp "$extr_mli" "$KOIKA5_DIR/ocaml/cuttlebone/extr.mli"
    # OCaml 5 dropped the top-level Pervasives module.
    sed -i.bak 's/Pervasives\./Stdlib./g' "$KOIKA5_DIR/ocaml/cuttlebone/extr.ml"
    rm -f "$KOIKA5_DIR/ocaml/cuttlebone/extr.ml.bak"
    # The Coq theory is already captured by the pre-extracted extr.ml; drop it
    # and the coq.extraction stanza so the OCaml part builds without coqc.
    mv "$KOIKA5_DIR/coq/dune" "$KOIKA5_DIR/coq/dune.disabled" 2>/dev/null || true
    sed -i.bak '/^(coq.extraction/,$d' "$KOIKA5_DIR/ocaml/cuttlebone/dune"
    rm -f "$KOIKA5_DIR/ocaml/cuttlebone/dune.bak"

    # 4. Build the cuttlec + koika.registry against OCaml 5.x.
    log_info "Building Kōika OCaml targets on OCaml $KOIKA5_REQUIRED_OCAML_VERSION..."
    if ! (cd "$KOIKA5_DIR" && eval "$(opam env --switch="$KOIKA5_SWITCH_NAME")" \
            && dune build @install 2>&1 | tee /tmp/koika5_build.log); then
        log_warning "Kōika OCaml 5.x build failed; keeping the 4.14.2 cuttlec. See /tmp/koika5_build.log"
        return 0
    fi

    log_success "Kōika cuttlec built on OCaml $KOIKA5_REQUIRED_OCAML_VERSION at '$KOIKA5_DIR'."
}

install_kalyx() {
    if [[ "$INSTALL_EXTERNAL" != "true" ]]; then
        return 0
    fi

    log_info "Setting up Kalyx (verified Kōika-to-Calyx compiler)..."

    if ! command -v opam &>/dev/null; then
        log_warning "opam not found. Kalyx requires opam (dune). Skipping Kalyx."
        return 0
    fi
    eval "$(opam env)" 2>/dev/null || true
    if ! command -v dune &>/dev/null; then
        log_warning "dune not found in the opam environment. Skipping Kalyx."
        return 0
    fi

    local KALYX_DIR="$SCRIPT_DIR/third_party/kalyx"
    if [[ -d "$KALYX_DIR" ]]; then
        log_info "Kalyx directory already exists. Pulling latest changes..."
        (cd "$KALYX_DIR" && git pull) || log_warning "Failed to update Kalyx. Using existing version."
    else
        mkdir -p "$(dirname "$KALYX_DIR")"
        if ! git clone https://github.com/ywci/kalyx.git "$KALYX_DIR"; then
            log_warning "Kalyx clone failed; skipping Kalyx."
            return 0
        fi
    fi

    log_info "Installing Kalyx (its own installer vendors the pinned Kōika clone and dune environment)..."
    if (cd "$KALYX_DIR" && ./install.sh); then
        log_success "Kalyx installed at third_party/kalyx."
    elif (cd "$KALYX_DIR" && eval "$(opam env)" && ./run.sh build); then
        log_success "Kalyx built (bare dune build) at third_party/kalyx."
    else
        log_warning "Kalyx build failed; the kalyx RTL backend will be unavailable."
        return 0
    fi
    local KALYX_BIN="$KALYX_DIR/_build/default/src/ocaml/bin/kalyx_main.exe"
    if [[ -x "$KALYX_BIN" ]]; then
        safe_smoke_test "Kalyx emitter" "$KALYX_BIN" --list
        mkdir -p "$SCRIPT_DIR/third_party/bin"
        ln -sf "$KALYX_BIN" "$SCRIPT_DIR/third_party/bin/kalyx"
        log_success "Kalyx emitter linked at third_party/bin/kalyx."
    fi

    # Calyx (Rust) turns the emitted .futil into synthesizable Verilog.
    if command -v calyx &>/dev/null; then
        log_info "Calyx already installed."
    elif command -v cargo &>/dev/null; then
        log_info "Installing the Calyx compiler under third_party/..."
        if cargo install --root "$SCRIPT_DIR/third_party" calyx; then
            log_success "Calyx installed under third_party/bin."
        else
            log_warning "cargo install calyx failed; the kalyx path will stop at .futil."
        fi
    else
        log_warning "cargo not found; the kalyx path will stop at .futil (install Rust to reach Verilog)."
    fi
}

install_drat_trim() {
    if [[ "$INSTALL_EXTERNAL" != "true" ]]; then
        return 0
    fi

    # drat-trim: fast C DRAT checker (source in its own third_party/drat-trim/
    # sub-folder; the Python check_drat is the fallback).  It validates the
    # large memory-CNF proofs (~1 min vs ~20 min in Python).
    local DRAT_DIR="$SCRIPT_DIR/third_party/drat-trim"
    local DRAT_SRC="$DRAT_DIR/drat-trim.c"
    local DRAT_BIN="$DRAT_DIR/drat-trim"

    if [[ -x "$DRAT_BIN" ]]; then
        log_info "drat-trim already built at third_party/drat-trim/drat-trim."
        return 0
    fi
    if [[ -x "$SCRIPT_DIR/build/drat-trim" ]]; then
        log_info "drat-trim already built at build/drat-trim."
        return 0
    fi
    if command -v drat-trim &>/dev/null; then
        log_info "drat-trim already installed."
        return 0
    fi

    local CC_BIN="${CC:-}"
    if [[ -z "$CC_BIN" ]]; then
        if command -v cc &>/dev/null; then
            CC_BIN=cc
        elif command -v gcc &>/dev/null; then
            CC_BIN=gcc
        else
            log_warning "No C compiler found; drat-trim (fast C DRAT checker) will be unavailable."
            return 0
        fi
    fi

    mkdir -p "$DRAT_DIR"
    if [[ ! -f "$DRAT_SRC" ]]; then
        log_info "Fetching drat-trim source into third_party/drat-trim/ ..."
        if ! curl -fsSL --retry 2 --retry-delay 10 --max-time 300 \
                -o "$DRAT_SRC" \
                "https://raw.githubusercontent.com/marijnheule/drat-trim/master/drat-trim.c"; then
            rm -f "$DRAT_SRC"
            log_warning "Could not fetch drat-trim.c; the fast (C) DRAT checker will be unavailable."
            return 0
        fi
    fi
    if "$CC_BIN" -O3 -o "$DRAT_BIN" "$DRAT_SRC" -lm; then
        chmod +x "$DRAT_BIN"
        log_success "drat-trim built at third_party/drat-trim/drat-trim."
    else
        log_warning "drat-trim build failed; the Python DRAT checker remains available."
    fi
}

install_mpfr() {
    if [[ "$INSTALL_EXTERNAL" != "true" ]]; then
        return 0
    fi

    # MPFR is required by the Bitwuzla build inside `cargo install rIC3`
    # (smtif-bitwuzla); there is one installed version, in its own prefix
    # third_party/mpfr/ (the source build tree third_party/mpfr-4.2.1/ and the
    # tarball are only used to build it and are removed afterwards).
    local MPFR_VERSION="4.2.1"
    local MPFR_PREFIX="$SCRIPT_DIR/third_party/mpfr"
    if [[ -f "$MPFR_PREFIX/lib/pkgconfig/mpfr.pc" ]]; then
        log_info "MPFR $MPFR_VERSION already installed at third_party/mpfr."
        return 0
    fi
    if command -v pkg-config &>/dev/null && pkg-config --exists mpfr 2>/dev/null; then
        log_info "System MPFR found ($(pkg-config --modversion mpfr)); using it."
        return 0
    fi

    local MPFR_TARBALL="$SCRIPT_DIR/third_party/mpfr.tar.xz"
    local MPFR_BUILD="$SCRIPT_DIR/third_party/mpfr-$MPFR_VERSION"
    if [[ ! -f "$MPFR_TARBALL" ]]; then
        log_info "Fetching MPFR $MPFR_VERSION source into third_party/ ..."
        if ! curl -fsSL --retry 2 --retry-delay 10 --max-time 600 \
                -o "$MPFR_TARBALL" \
                "https://ftp.gnu.org/gnu/mpfr/mpfr-$MPFR_VERSION.tar.xz"; then
            rm -f "$MPFR_TARBALL"
            log_warning "Could not fetch MPFR $MPFR_VERSION; rIC3's Bitwuzla dependency may not build."
            return 0
        fi
    fi
    if [[ ! -d "$MPFR_BUILD" ]]; then
        mkdir -p "$MPFR_BUILD" && tar xJf "$MPFR_TARBALL" -C "$MPFR_BUILD" --strip-components=1 || {
            log_warning "Could not unpack MPFR source."
            return 0
        }
    fi
    log_info "Building MPFR $MPFR_VERSION into third_party/mpfr/ ..."
    if (cd "$MPFR_BUILD" && ./configure --prefix="$MPFR_PREFIX" >/dev/null 2>&1 \
            && make -j4 >/dev/null 2>&1 && make install >/dev/null 2>&1); then
        # keep a single installed copy: drop the source build tree + tarball
        rm -rf "$MPFR_BUILD" "$MPFR_TARBALL"
        log_success "MPFR $MPFR_VERSION installed at third_party/mpfr."
    else
        log_warning "MPFR build failed; rIC3's Bitwuzla dependency may not build."
    fi
}

install_ric3() {
    if [[ "$INSTALL_EXTERNAL" != "true" ]]; then
        return 0
    fi

    local RIC3_BIN="$SCRIPT_DIR/third_party/bin/ric3"
    if [[ -x "$RIC3_BIN" ]]; then
        log_info "rIC3 already installed at third_party/bin/ric3."
        safe_smoke_test "ric3 --help" "$RIC3_BIN" --help
        return 0
    fi
    if command -v ric3 &>/dev/null; then
        log_info "rIC3 already installed."
        safe_smoke_test "ric3 --help" ric3 --help
        return 0
    fi
    if ! command -v cargo &>/dev/null; then
        log_warning "cargo not found; rIC3 (IC3/PDR backend) will be unavailable."
        return 0
    fi

    # Bitwuzla (built by cargo install rIC3) needs MPFR + GMP.  Point pkg-config
    # at third_party/mpfr and the compiler at Homebrew's GMP when available.
    if [[ -d "$SCRIPT_DIR/third_party/mpfr/lib/pkgconfig" ]]; then
        export PKG_CONFIG_PATH="$SCRIPT_DIR/third_party/mpfr/lib/pkgconfig${PKG_CONFIG_PATH:+:$PKG_CONFIG_PATH}"
    fi
    if command -v brew &>/dev/null; then
        local GMP_PREFIX
        GMP_PREFIX="$(brew --prefix gmp 2>/dev/null || true)"
        if [[ -n "$GMP_PREFIX" && -d "$GMP_PREFIX/lib" ]]; then
            export LIBRARY_PATH="$GMP_PREFIX/lib${LIBRARY_PATH:+:$LIBRARY_PATH}"
            export CPATH="$GMP_PREFIX/include${CPATH:+:$CPATH}"
        fi
    fi

    # rIC3's native deps (cadical / kissat / bitwuzla) need cmake + meson.
    # Install them into the venv if the system has no copy.
    local VENV_PY="$SCRIPT_DIR/.venv/bin/python"
    if [[ -x "$VENV_PY" ]]; then
        if ! command -v cmake &>/dev/null || ! command -v meson &>/dev/null || ! command -v ninja &>/dev/null; then
            "$VENV_PY" -m pip install -q cmake meson ninja || true
        fi
        export PATH="$SCRIPT_DIR/.venv/bin:$PATH"
    fi

    log_info "Installing rIC3 (default mc_prover) under third_party/ ..."

    local RIC3_VERSION="1.5.2"
    local RIC3_NIGHTLY="nightly-2025-12-01"
    local RIC3_INSTALLED=false
    if command -v rustup &>/dev/null; then
        rustup toolchain install "$RIC3_NIGHTLY" --profile minimal >/dev/null 2>&1 || true
        if cargo "+$RIC3_NIGHTLY" --version &>/dev/null; then
            if cargo "+$RIC3_NIGHTLY" install "rIC3@$RIC3_VERSION" --root "$SCRIPT_DIR/third_party"; then
                RIC3_INSTALLED=true
            fi
        fi
    fi
    if [[ "$RIC3_INSTALLED" != "true" ]] && RUSTC_BOOTSTRAP=1 cargo install "rIC3@$RIC3_VERSION" --root "$SCRIPT_DIR/third_party"; then
        RIC3_INSTALLED=true
    fi
    if [[ "$RIC3_INSTALLED" == "true" ]]; then
        log_success "rIC3 installed at third_party/bin/ric3."
        if [[ -x "$RIC3_BIN" ]]; then
            safe_smoke_test "ric3 --help" "$RIC3_BIN" --help
        fi
    else
        log_warning "cargo install rIC3 failed; the rIC3 IC3 backend will be unavailable."
    fi
}

install_symbiyosys() {
    if [[ "$INSTALL_EXTERNAL" != "true" ]]; then
        return 0
    fi

    local need_sby=false
    local need_z3=false

    if command -v sby &>/dev/null; then
        log_info "SymbiYosys (sby) already installed."
    else
        need_sby=true
    fi

    if command -v z3 &>/dev/null; then
        log_info "Z3 already installed."
    else
        need_z3=true
    fi

    if ! $need_sby && ! $need_z3; then
        safe_smoke_test "sby --help" sby --help
        safe_smoke_test "z3 --version" z3 --version
        return 0
    fi

    log_info "Installing missing model‑checking tools..."

    if command -v apt-get &>/dev/null; then
        if $need_z3; then
            safe_apt_update || true
            if sudo apt-get install -y z3; then
                log_success "Installed z3 via apt."
                need_z3=false
            else
                log_warning "apt install z3 failed. Install manually: https://github.com/Z3Prover/z3"
            fi
        fi
        if $need_sby; then
            log_warning "SymbiYosys (sby) is not in the distro repos; install it manually:"
            echo "  release tarball: https://github.com/YosysHQ/symbiyosys/releases"
            echo "  or OSS CAD Suite: https://github.com/YosysHQ/oss-cad-suite-build"
        fi
    elif command -v brew &>/dev/null; then
        if $need_sby; then
            if brew install yosys symbiyosys; then
                need_sby=false
            else
                log_warning "brew install symbiyosys failed. Please install manually."
            fi
        fi
        if $need_z3; then
            if brew install z3; then
                need_z3=false
            else
                log_warning "brew install z3 failed. Please install manually."
            fi
        fi
        if ! $need_sby && ! $need_z3; then
            log_success "Model‑checking tools installed via Homebrew."
        fi
        # ABC pdr's .pla/fold semantics are version-sensitive (B7 clause
        # mining).  Log the tested baseline and warn on drift.
        if command -v yosys-abc &>/dev/null; then
            local _abc_ver
            _abc_ver="$(yosys-abc -c 'version' 2>/dev/null | grep -o 'ABC [0-9.]*' | head -1 || true)"
            log_info "yosys-abc ($_abc_ver) — tested baseline: ABC 1.01."
        fi
    else
        if $need_sby; then
            log_warning "Could not detect a package manager. SymbiYosys must be installed manually."
            echo "  Installation instructions: https://symbiyosys.readthedocs.io/en/latest/install.html"
        fi
        if $need_z3; then
            log_warning "Z3 must be installed manually. See https://github.com/Z3Prover/z3"
        fi
        return 0
    fi

    command -v sby &>/dev/null && safe_smoke_test "sby --help" sby --help
    command -v z3 &>/dev/null && safe_smoke_test "z3 --version" z3 --version
}

verify_imports() {
    local py="python"
    if ! command -v "$py" &>/dev/null; then
        py="$PYTHON"
    fi
    if ! command -v "$py" &>/dev/null; then
        log_error "No Python interpreter found in the virtual environment (looked for 'python' and '$PYTHON')."
    fi
    if ! "$py" -c "import yaml; import jsonschema; import click; import pytest; import mcp"; then
        log_error "Core Python imports failed. Check the virtual environment."
    fi
    log_info "Core imports OK"
}

usage() {
    cat <<EOF
${BOLD}InterScope Installation Script${RESET}

${BOLD}Usage:${RESET}
  $0 [OPTIONS]

${BOLD}Options:${RESET}
  -h, --help            Show this help message and exit.
  --no-external         Skip installation of external tools (rocq‑mcp, ACL2, acl2‑mcp, Kōika, Kalyx, iverilog, SymbiYosys, drat-trim, rIC3).
  --install-koika-switch  Automatically create the correct opam switch for Kōika (OCaml 4.14.2 + Coq 8.18).

${BOLD}Description:${RESET}
  Sets up a Python virtual environment using uv and installs all required
  Python packages.  It also attempts to install external verification tools
  (rocq‑mcp, ACL2, acl2‑mcp, Kōika, SymbiYosys with Z3, drat-trim, and rIC3) using the system
  package manager or opam.  If automatic installation fails, clear instructions are printed.
EOF
}

while [[ $# -gt 0 ]]; do
    case "$1" in
        -h|--help)
            usage
            exit 0
            ;;
        --no-external)
            INSTALL_EXTERNAL=false
            shift
            ;;
        --install-koika-switch)
            KOIKA_INSTALL_SWITCH=true
            shift
            ;;
        *)
            log_error "Unknown option: $1"
            ;;
    esac
done

log_info "InterScope installation"
log_info "INSTALL_EXTERNAL=$INSTALL_EXTERNAL"

ensure_uv
setup_venv
install_python_deps
verify_imports

install_acl2_binary
install_acl2_mcp
install_rocq_mcp
install_iverilog
install_koika
install_kalyx
install_symbiyosys
install_drat_trim
install_mpfr
install_ric3

if [[ "$INSTALL_EXTERNAL" == "true" ]]; then
    if [[ -n "${KOIKA_SWITCH_NAME:-}" ]] && opam switch list --short 2>/dev/null | grep -q "^${KOIKA_SWITCH_NAME}$"; then
        echo ""
        echo "${YELLOW}${BOLD}IMPORTANT:${RESET} Kōika uses its own opam switch '$KOIKA_SWITCH_NAME' (Coq 8.18 / OCaml 4.14)."
        echo "  Activate it before running the project:"
        echo "    opam switch $KOIKA_SWITCH_NAME"
        echo "    eval \$(opam env)"
        echo "  The cuttlec runs on a second switch '$KOIKA5_SWITCH_NAME' (OCaml $KOIKA5_REQUIRED_OCAML_VERSION),"
        echo "  which the 'koika' wrapper selects automatically."
        echo ""
    fi

    if command -v pet &>/dev/null; then
        log_info "pet (coq-lsp) is available – interactive proof features are ready."
    else
        log_warning "pet not found.  Interactive Coq features (skeleton proof, PERF) will not work."
        echo "  Install coq-lsp with: opam install coq-lsp"
    fi
fi

# Create a local .env from the committed template (never overwrites an existing one).
if [[ -f "$SCRIPT_DIR/.env.example" && ! -f "$SCRIPT_DIR/.env" ]]; then
    cp "$SCRIPT_DIR/.env.example" "$SCRIPT_DIR/.env"
    log_info "Created .env from .env.example. Edit it to set your LLM API keys."
fi

log_success "Installation completed successfully."
