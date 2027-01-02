# src/isir/lowering/koika_to_rtl.py
#
# ISIR → Verilog RTL via Kōika's Coq DSL.
# - Resolves parameterized types (e.g., DATA_WIDTH) to integer widths.
# - Skips memory and unsupported arithmetic actions to keep the design compilable.
# - Post-processes the Verilog to expose input ports and normalize clock/reset names.

import json
import os
import resource as _resource
import shlex
import shutil
import subprocess
import tempfile
import re
from pathlib import Path
from typing import Optional, List, Tuple, Dict, Any
from isir.dialects import isir, rtl
from isir.utils.expr import (parse_sexpr, ExprError, expr_to_string,
                              unfold_user_functions, collapse_minmax,
                              fold_constants)
from isir.utils.logger import get_logger
from isir.utils.config_loader import get_project_root


def _raise_stack_limit() -> None:
    """Raise the process stack limit so the OCaml compiler (ocamlopt, driven by
    cuttlec) does not stack-overflow on large extracted designs (e.g. cn04's
    deeply-nested min/max rules).  Best-effort: a sandbox/seccomp may forbid
    ``setrlimit``, in which case this is a no-op."""
    try:
        soft, hard = _resource.getrlimit(_resource.RLIMIT_STACK)
        if soft != _resource.RLIM_INFINITY and hard != _resource.RLIM_INFINITY:
            _resource.setrlimit(_resource.RLIMIT_STACK, (hard, hard))
    except Exception:
        pass

logger = get_logger(__name__)


def _merged_action(actions: List[str]) -> str:
    """Combine write actions into a single Kōika action as a flat ``UProgn``.

    ``a; b; c; ...`` is left-associative ``USeq`` and extracts to a left-nested
    ``USeq (USeq ...)`` tree; ``ocamlopt``'s code generator overflows on such a
    deeply-nested extracted expression for large designs (cn04).  ``UProgn
    [a; b; c; ...]`` is a flat *list* of actions — semantically identical (it
    desugars to the same write priority via ``uprogn``) — and extracts to a
    list literal, which compiles in constant nesting depth.
    """
    items = "; ".join(f"{{{{ {a} }}}}" for a in actions)
    return f"USugar (UProgn [{items}])"


def _fold_nat_succ_chains(ml_file: Path) -> None:
    """Fold constant ``Stdlib.Int.succ`` chains in the extracted OCaml to ints.

    Coq ``nat`` literals (the bit-vector *widths* in ``|w`dN|``) extract to
    unary ``Stdlib.Int.succ (Stdlib.Int.succ (... 0))`` chains.  A large design
    can carry >100k of these, bloating the ``.ml`` enough that ocamlopt overflows
    while compiling it.  They are pure constants, so folding them to a single
    integer literal is exact and only touches literal chains (``succ`` applied to
    a variable is left untouched).
    """
    text = ml_file.read_text()
    succ = "Stdlib.Int.succ"
    n = len(text)
    out: List[str] = []
    i = 0
    while i < n:
        if not text.startswith(succ, i):
            out.append(text[i])
            i += 1
            continue
        k = i
        depth = 0
        leaf = None
        ok = True
        while True:
            if not text.startswith(succ, k):
                ok = False
                break
            k += len(succ)
            while k < n and text[k] in " \t\n":
                k += 1
            if k < n and text[k] == "(":
                depth += 1
                k += 1
                while k < n and text[k] in " \t\n":
                    k += 1
                continue
            if k < n and text[k].isdigit():
                m = k
                while m < n and text[m].isdigit():
                    m += 1
                leaf = int(text[k:m])
                k = m
                break
            ok = False
            break
        if not ok or leaf is None:
            out.append(text[i:i + len(succ)])
            i += len(succ)
            continue
        closed = 0
        while closed < depth and k < n:
            while k < n and text[k] in " \t\n":
                k += 1
            if k < n and text[k] == ")":
                k += 1
                closed += 1
            else:
                break
        if closed != depth:
            out.append(text[i:i + len(succ)])
            i += len(succ)
            continue
        out.append(str(leaf + depth + 1))
        i = k
    ml_file.write_text("".join(out))


def _normalize_ocaml5_compat(ml_file: Path) -> None:
    """Rewrite the extracted OCaml so it compiles under both OCaml 4 and 5.

    OCaml 5 removed the top-level ``Pervasives`` module (its contents moved to
    ``Stdlib``).  Kōika's extraction still emits ``Pervasives.succ`` (from
    ``Extract Inductive Vect.index' => int [ "0" "Pervasives.succ" ]``), so
    rewrite it to ``Stdlib.succ`` — valid on both OCaml 4 and 5.
    """
    text = ml_file.read_text()
    if "Pervasives." in text:
        ml_file.write_text(text.replace("Pervasives.", "Stdlib."))


def _find_ocaml5_toolchain() -> Optional[Tuple[str, str]]:
    """Return ``(cuttlec, env_prefix)`` for an OCaml 5.x Kōika build, or None.

    OCaml 5.x fixes the ocamlopt GADT-codegen stack-overflow that 4.14.2 hits on
    large extracted designs (cn04).  Enable it by pointing ``KOIKA5_DIR`` at a
    Kōika checkout whose OCaml part was built against OCaml 5.x; ``OPAM5_ROOT``
    and ``OPAM5_SWITCH`` name the opam root/switch holding that OCaml 5.x
    compiler.  ``env_prefix`` is the bash preamble that activates that switch and
    makes its ``koika.registry`` findable before ``exec``ing cuttlec.
    """
    koika5_dir = os.environ.get("KOIKA5_DIR")
    if not koika5_dir:
        return None
    cuttlec = Path(koika5_dir) / "_build/default/ocaml/cuttlec.exe"
    install_lib = Path(koika5_dir) / "_build/install/default/lib"
    if not cuttlec.exists() or not install_lib.is_dir():
        return None
    opam_root = os.environ.get("OPAM5_ROOT", str(Path.home() / ".opam5"))
    switch = os.environ.get("OPAM5_SWITCH", "ocaml5")
    env_prefix = (
        f'eval "$(opam env --root={shlex.quote(opam_root)} '
        f'--switch={shlex.quote(switch)} 2>/dev/null)" && '
        f'export OCAMLPATH="{shlex.quote(str(install_lib))}:${{OCAMLPATH:-}}" && '
    )
    return (str(cuttlec), env_prefix)


from dataclasses import dataclass


@dataclass
class LoweringDiagnostic:
    """A rule/op dropped during lowering: the model checker sees a REDUCED design."""
    design: str
    item: str          # rule / rule:dest
    op: str
    reason: str
    kind: str = "rule_dropped"


_LOWERING_DIAGNOSTICS: List[LoweringDiagnostic] = []


def get_lowering_diagnostics() -> List[LoweringDiagnostic]:
    """Diagnostics of the most recent `_generate_coq_design` call."""
    return list(_LOWERING_DIAGNOSTICS)


def clear_lowering_diagnostics() -> None:
    _LOWERING_DIAGNOSTICS.clear()


_LAST_LOWERED_RULE_COUNT = 0


def get_last_lowered_rule_count() -> int:
    """Number of merged rule bodies that survived the most recent lowering."""
    return _LAST_LOWERED_RULE_COUNT

# Blackbox (uninterpreted) function names for the current design; used by
# `_coq_bits_expr` to emit `extcall` for external calls.  Kōika's `extcall`
# signature is `Sig 1` (single argument), so only single-argument blackboxes are
# extcall-able; multi-argument ones are skipped in the RTL lowering.
_BLACKBOX_NAMES = set()
_MULTIARG_BLACKBOXES = set()
_BLACKBOX_SIGNATURES: Dict[str, Dict[str, Any]] = {}
# Opt-in (Option A) Kōika memory-array lowering.  Memories are emitted as
# array_t registers; dynamic mem_read/mem_write are expanded over constants.
_ENABLE_MEMORY_LOWERING = os.environ.get("ISIR_KOIKA_MEMORY") == "1"
_MEM_SHAPES: Dict[str, Tuple[int, int]] = {}


def _memory_shape(state):
    """(element width, depth) for a memory state, or None (dict or string type)."""
    dt = getattr(state, "data_type", "")
    if isinstance(dt, dict):
        if dt.get("type") == "memory" and dt.get("depth"):
            em = re.match(r"(?:bits<)?(\d+)(?:>)?$", str(dt.get("elem", "")))
            if em:
                return (int(em.group(1)), int(dt["depth"]))
        return None
    mm = re.match(r"memory\(bits<(\d+)>,\s*(\d+)\)", str(dt))
    return (int(mm.group(1)), int(mm.group(2))) if mm else None


class KoikaToRTLError(Exception):
    """Raised when lowering or compilation fails."""
    pass


def convert(
    spec_module: isir.SpecModule,
    output_dir: Path,
    koika_path: Optional[str] = None,
    keep_temp: bool = False,
    diff_ops: bool = False
) -> rtl.RTLModuleContainer:
    """Lower a SpecModule to Verilog RTL. External inputs are internalized and exposed."""
    output_dir = Path(output_dir).resolve()
    output_dir.mkdir(parents=True, exist_ok=True)
    _raise_stack_limit()

    design_name = spec_module.name
    original_inputs = list(spec_module.inputs)

    params: Dict[str, int] = {}
    for name, param_info in spec_module.parameters.items():
        if not isinstance(param_info, dict):
            continue
        default = param_info.get("default")
        if isinstance(default, int):
            params[name] = default
        elif isinstance(default, str):
            try:
                params[name] = int(default)
            except ValueError:
                logger.warning("Could not parse parameter '%s' default '%s' as int; skipping.", name, default)

    # Internalize inputs – they become plain registers for synthesis
    internal_spec = _internalize_inputs(spec_module)

    # 1. Generate Coq file (no external inputs, problematic actions skipped)
    coq_file = output_dir / f"{design_name}.v"
    logger.info("Generating Kōika Coq file for '%s'", design_name)
    coq_code = _generate_coq_design(internal_spec, params, diff_ops=diff_ops)
    _diagnostics = get_lowering_diagnostics()
    coq_file.write_text(coq_code, encoding="utf-8")

    # 2. Locate (or build) the Kōika Coq library
    project_root = get_project_root()
    default_koika_dir = str(project_root / "third_party" / "koika")
    koika_dir = os.environ.get("KOIKA_DIR", default_koika_dir)

    coq_path, coq_flag = _find_or_build_koika_coq_path(koika_dir)

    # 3. Compile with coqc → OCaml extraction
    coqc_cmd = _opam_coqc_command(coq_flag, coq_path, coq_file)
    logger.info("Compiling Coq: %s", " ".join(coqc_cmd))
    try:
        subprocess.run(coqc_cmd, capture_output=True, text=True, timeout=300, cwd=str(output_dir), check=True)
    except subprocess.CalledProcessError as e:
        logger.error("coqc failed:\n%s", e.stderr)
        raise KoikaToRTLError(f"Coq compilation failed: {e.stderr[:500]}")

    ml_file = output_dir / f"{design_name}.ml"
    if not ml_file.exists():
        raise KoikaToRTLError("Coq extraction did not produce %s.ml" % design_name)
    (output_dir / f"{design_name}.mli").touch()

    # Fold the unary `Stdlib.Int.succ` chains that Coq's `nat` extraction emits
    # for bit-vector widths.  They are pure constants, but a large design carries
    # >100k of them and ocamlopt overflows while compiling the resulting `.ml`.
    _fold_nat_succ_chains(ml_file)
    # OCaml 5 dropped `Pervasives`; rewrite it so the .ml compiles on 4 and 5.
    _normalize_ocaml5_compat(ml_file)

    # 4. Invoke cuttlec on the extracted OCaml.  Prefer an OCaml 5.x Kōika build
    # when configured (KOIKA5_DIR): 4.14.2's GADT codegen stack-overflows on
    # large extracted designs (cn04), while 5.x compiles them.
    ocaml5 = _find_ocaml5_toolchain()
    if ocaml5 is not None:
        compiler5, env_prefix = ocaml5
        # Run through bash to activate the OCaml 5.x switch (so cuttlec's
        # `ocamlfind ocamlopt` is 5.x) and expose its `koika.registry`.
        cmd = ["bash", "-c",
               "ulimit -s unlimited 2>/dev/null; " + env_prefix +
               "exec " + shlex.quote(compiler5) + " " +
               shlex.quote(str(ml_file)) + " -T verilog -o " +
               shlex.quote(str(output_dir))]
        cuttlec_timeout = 3600
        logger.info("Invoking Kōika compiler (OCaml 5.x): %s", " ".join(cmd))
    else:
        compiler = _find_compiler(koika_path)
        # Run through bash so we can raise the stack limit first: ocamlopt (which
        # cuttlec drives to build the simulator .kpkg) stack-overflows on large
        # designs, and `ulimit -s` in a fresh shell is the most portable fix.
        cmd = ["bash", "-c",
               "ulimit -s unlimited 2>/dev/null; exec " +
               shlex.quote(str(compiler)) + " " +
               shlex.quote(str(ml_file)) + " -T verilog -o " +
               shlex.quote(str(output_dir))]
        cuttlec_timeout = 300
        logger.info("Invoking Kōika compiler: %s", " ".join(cmd))
    try:
        subprocess.run(cmd, capture_output=True, text=True, timeout=cuttlec_timeout, cwd=str(output_dir), check=True)
    except subprocess.CalledProcessError as e:
        logger.error("Kōika compiler stderr:\n%s", e.stderr)
        raise KoikaToRTLError(f"Kōika compilation failed: {e.stderr[:500]}")

    # 5. Locate generated Verilog
    verilog_path = output_dir / f"{design_name}.v"
    if not verilog_path.exists():
        nested = output_dir / f"{design_name}.v" / f"{design_name}.v"
        if nested.exists():
            verilog_path = nested
        else:
            for candidate in sorted(output_dir.rglob("*.v")):
                verilog_path = candidate
                break
    if not verilog_path.exists():
        raise KoikaToRTLError("Kōika compiler did not produce a Verilog file")

    # Read generated Verilog and apply fixes for Verilator compatibility
    raw_verilog_content = verilog_path.read_text()
    
    # Normalize Clock and Reset naming conventions
    modified_verilog = raw_verilog_content.replace("CLK", "clk").replace("RST_N", "rst_n")
    
    modified_verilog = re.sub(
        r"(reg\s*(?:\[[^\]]+\])?\s*\w+\s*(/\*.*?\*/)?)\s*=\s*[^;]+;",
        r"\1;",
        modified_verilog
)
    
    # Post-process to inject the expected Inp_ top-level ports into the Verilog module
    port_declarations = []
    input_assigns = []
    for inp in original_inputs:
        # Resolve parameterised type before computing width
        resolved_type = _resolve_type(inp.data_type, params)
        w = _safe_width(resolved_type)
        cap_name = _reg_ctor(inp.name)
        port_declarations.append(f"  input [{w-1}:0] Inp_{inp.name},")

        # Make the internalized input a combinational wire driven by the port,
        # instead of a register latched on the clock.  The Kōika backend registers
        # every input (X <= Inp_x), which shifts all input-dependent state one
        # cycle later; exposing the port directly removes that latency.
        modified_verilog = re.sub(
            rf"reg(\[[^\]]+\])?\s*{cap_name}\b(\s*/\*[^*]*\*/)?",
            rf"wire\1 {cap_name}\2",
            modified_verilog, count=1
)
        # Drop the reset, the self-hold, and the latch to the (now wire) input.
        modified_verilog = re.sub(
            rf"{cap_name}\b\s*<=\s*\d+'[bdh][0-9a-fA-F_xXzZ?]+\s*;", "", modified_verilog
)
        modified_verilog = re.sub(
            rf"{cap_name}\b\s*<=\s*{cap_name}\b\s*;", "", modified_verilog
)
        modified_verilog = re.sub(
            rf"{cap_name}\b\s*<=\s*Inp_{inp.name}\s*;", "", modified_verilog
)
        input_assigns.append(f"  assign {cap_name} = Inp_{inp.name};")

    if port_declarations:
        # Inject input ports right after the module declaration statement
        module_pattern = rf"(module\s+{design_name}\s*\()"
        ports_str = "\n" + "\n".join(port_declarations) + "\n"
        modified_verilog = re.sub(module_pattern, r"\1" + ports_str, modified_verilog)

    if input_assigns:
        # Place continuous input assignments AFTER the wire declarations
        # (immediately before the first always block).  Inserting them right
        # after the module header referenced wires before their declaration
        # (iverilog: "Net Reg_X is not defined in this context").
        _always_idx = modified_verilog.find("always @")
        if _always_idx != -1:
            modified_verilog = (
                modified_verilog[:_always_idx] + "\n".join(input_assigns) + "\n"
                + modified_verilog[_always_idx:]
            )
        else:
            modified_verilog = re.sub(
                r"(module\s+\w+\s*\([^)]*\)\s*;)\n",
                r"\1\n" + "\n".join(input_assigns) + "\n",
                modified_verilog, count=1
            )

    # Add suppression for initialization layouts and format limits
    lint_suppression = "/* verilator lint_off PROCASSINIT */\n"
    modified_verilog = lint_suppression + modified_verilog

    # Append a zero-returning stub for each blackbox so the extcall'd module
    # resolves. The direct path and the reference both treat an uninterpreted
    # function as returning 0, so the stub matches that semantics.
    for name, sig in _BLACKBOX_SIGNATURES.items():
        ret_type = sig.get("return", "bits<1>")
        rw = _safe_width(_resolve_type(ret_type, params))
        param_types = sig.get("params", [])
        pw = _safe_width(_resolve_type(param_types[0], params)) if param_types else 1
        modified_verilog += (
            f"\nmodule {name}(input clk, input rst_n, input [{pw - 1}:0] arg, "
            f"output reg [{rw - 1}:0] out);\n"
            f"  always @(posedge clk) out <= {rw}'d0;\n"
            f"endmodule\n"
)

    verilog_path.write_text(modified_verilog, encoding="utf-8")

    # 6. Build RTL container and populate mapping entries using proper MappingEntry
    mapping_entries = []
    for inp in original_inputs:
        resolved_type = _resolve_type(inp.data_type, params)
        w = _safe_width(resolved_type)
        entry = rtl.MappingEntry(
            rtl_signal=f"Inp_{inp.name}",
            isir_ref=f"module.inputs[name={inp.name}]",
            kind="input_internalized",
            width=w
)
        mapping_entries.append(entry)

    mapping = rtl.RTLMapping(design_name=design_name, entries=mapping_entries)
    with open(output_dir / "mapping.json", "w") as f:
        json.dump(mapping.to_json(), f, indent=2)

    rtl_module = rtl.RTLModule(name=design_name, raw_verilog=modified_verilog, file_path=verilog_path)
    return rtl.RTLModuleContainer(modules={design_name: rtl_module}, mapping=mapping, design_name=design_name,
                                  diagnostics=list(_diagnostics))


def _internalize_inputs(spec_module: isir.SpecModule) -> isir.SpecModule:
    """Return a copy where every input is turned into a register."""
    import copy
    mod = copy.deepcopy(spec_module)
    for inp in mod.inputs:
        init = False if inp.data_type == "bool" else 0
        mod.state_ops.append(isir.SpecStateOp(
            state_name=inp.name, kind="register", data_type=inp.data_type, initial=init
))
    # Also internalize outputs that a rule writes (they become registers, since
    # the Kōika reg_t is register-only and cannot express combinational outputs).
    output_types = {o.name: o.data_type for o in mod.outputs}
    state_names = {s.state_name for s in mod.state_ops}
    for r in mod.rule_ops:
        for act in r.actions:
            try:
                e = parse_sexpr(act)
            except ExprError:
                continue
            if isinstance(e, list) and e and e[0] == "write" and len(e) == 3 and isinstance(e[1], str):
                name = e[1]
                if name in output_types and name not in state_names:
                    mod.state_ops.append(isir.SpecStateOp(
                        state_name=name, kind="register", data_type=output_types[name], initial=0
))
                    state_names.add(name)
    mod.inputs = []
    return mod


def _find_or_build_koika_coq_path(koika_dir: str) -> Tuple[str, str]:
    """Return (path, flag). Build and install the Coq libraries if necessary."""
    path, flag = _try_find_koika_coq_path(koika_dir)
    if path is not None:
        return path, flag

    if not Path(koika_dir).is_dir():
        raise KoikaToRTLError(
            f"Kōika source directory '{koika_dir}' does not exist. "
            "Run './install.sh' (external mode) to clone and build Kōika, "
            "or set KOIKA_DIR to an existing Kōika checkout."
        )

    logger.info("Kōika Coq libraries not found; building and installing them now...")
    # `make configure` needs GNU make 4; macOS ships make 3.81, which fails
    # with "commands commence before first target".  install.sh uses empty
    # dune.inc stubs instead — mirror that here.
    _run_in_opam_env(
        f"cd {koika_dir} && "
        "for d in examples tests; do "
        "[ -f \"$d/dune\" ] && [ ! -f \"$d/dune.inc\" ] && touch \"$d/dune.inc\"; "
        "done && dune build @install && dune install",
        timeout=600
)

    path, flag = _try_find_koika_coq_path(koika_dir)
    if path is not None:
        return path, flag

    raise KoikaToRTLError(
        "Cannot locate Kōika Coq libraries even after building and installing. "
        "Check the Koika installation."
)


def _try_find_koika_coq_path(koika_dir: str) -> Tuple[Optional[str], Optional[str]]:
    """Return (path, flag) or (None, None)."""
    koika_root = Path(koika_dir)
    candidates = [
        (koika_root / "_build/install/default/lib/coq/user-contrib", "Koika"),
        (koika_root / "_build/default/coq", "Koika"),
        (koika_root / "coq", "Koika")
    ]
    for path, logical in candidates:
        if not path.is_dir():
            # Skip nonexistent paths: coqc merely warns about a missing `-Q`
            # directory and can still return rc=0 when the opam switch
            # provides the Koika libs — which would silently report a
            # phantom library path.
            continue
        for flag in ("-Q", "-R"):
            if _test_coq_import(path, logical, flag):
                logger.info("Using Coq library path: %s with %s", path, flag)
                return str(path), flag
    return None, None


def _test_coq_import(path: Path, logical: str, flag: str) -> bool:
    """Check coqc can import Koika.Frontend using a temporary file."""
    if not path.is_dir():
        return False
    try:
        with tempfile.TemporaryDirectory() as tmpdir:
            test_file = Path(tmpdir) / "test_import.v"
            test_file.write_text("Require Import Koika.Frontend.\n")
            cmd = (
                f"eval $(opam env) && "
                f"coqc {flag} {path} {logical} {test_file}"
)
            subprocess.run(["bash", "-c", cmd], capture_output=True, timeout=15, check=True)
            return True
    except subprocess.CalledProcessError:
        return False


def _run_in_opam_env(cmd: str, timeout: int = 60) -> None:
    """Execute a shell command inside the opam environment."""
    full_cmd = f"eval $(opam env) && {cmd}"
    try:
        subprocess.run(["bash", "-c", full_cmd], capture_output=True, timeout=timeout, check=True)
    except subprocess.CalledProcessError as e:
        raise KoikaToRTLError(f"Command failed: {cmd}\n{e.stderr}")


def _opam_coqc_command(flag: str, path: str, coq_file: Path) -> List[str]:
    """coqc invocation inside opam env."""
    return [
        "bash", "-c",
        f'ulimit -s unlimited 2>/dev/null; eval $(opam env) && coqc {flag} {path} Koika {coq_file}'
    ]


def _find_compiler(koika_path: Optional[str]) -> Path:
    if koika_path:
        candidate = Path(koika_path)
        if candidate.exists():
            return candidate
        raise KoikaToRTLError(f"Kōika compiler not found at '{koika_path}'")
    path = shutil.which("koika")
    if path:
        return Path(path)
    for loc in [Path.home() / ".opam" / "default" / "bin" / "koika", Path("/usr/local/bin/koika")]:
        if loc.exists():
            return loc
    raise KoikaToRTLError("Kōika compiler binary not found")


def _capitalize(name: str) -> str:
    return name[0].upper() + name[1:] if name else name


def _reg_ctor(name: str) -> str:
    """Constructor name for a register in the generated `reg_t` inductive.

    Prefixed with ``Reg_`` so no user register name can collide with the
    generated identifiers (`R`/`RegT`, `reg_t`, `rule_name_t`, …).  A register
    literally named ``r`` used to produce a constructor ``R`` that collided
    with the type-function definition (Coq: "R already exists").
    """
    return "Reg_" + _capitalize(name)


def _first_unsupported_op(expr: Any) -> Optional[str]:
    """Return the first operator that `_has_unsupported_ops` would reject."""
    if isinstance(expr, list) and len(expr) > 0:
        op = expr[0]
        if op in ("mem_read", "mem_write", "slice", "mul", "mul_full", "div", "mod"):
            return op
        if op in _MULTIARG_BLACKBOXES:
            return op
        for arg in expr[1:]:
            found = _first_unsupported_op(arg)
            if found:
                return found
    return None


def _safe_width(data_type: str) -> int:
    """Return bit width, defaulting to 32 if the type string cannot be parsed."""
    try:
        return _koika_width(data_type)
    except (ValueError, KeyError):
        logger.warning("Could not parse width from type '%s'; defaulting to 32.", data_type)
        return 32


def _koika_width(data_type: str) -> int:
    """Return bit width. Assumes the type is already concrete (no parameters)."""
    if data_type == "bool": return 1
    if data_type.startswith("bits<"):
        return int(data_type[5:-1])
    m = re.match(r"^signed<bits<(\d+)>>$", data_type)
    if m:
        return int(m.group(1))
    raise ValueError(f"Unrecognized type: {data_type}")


def _resolve_type(type_spec: str, params: Dict[str, int]) -> str:
    """Replace parameter names in a type string with their integer values."""
    result = type_spec
    for name, value in params.items():
        result = result.replace(name, str(value))
    return result


def _has_unsupported_ops(expr: Any, diff_ops: bool = False) -> bool:
    """Return True if the expression contains operators that cannot be lowered."""
    if isinstance(expr, list) and len(expr) > 0:
        op = expr[0]
        if op == "mem_read":
            return not _ENABLE_MEMORY_LOWERING
        if op == "mem_write":
            return (not _ENABLE_MEMORY_LOWERING) and (not diff_ops)
        if op in ("mul", "mul_full", "div"):
            return True
        if not diff_ops and op in ("slice", "mod"):
            return True
        if op in _MULTIARG_BLACKBOXES:
            return True
        for arg in expr[1:]:
            if _has_unsupported_ops(arg, diff_ops=diff_ops):
                return True
    return False


def _collect_reads(expr: Any, acc: Optional[set] = None) -> set:
    """Return the set of register names read by an S-expression (`read` nodes)."""
    if acc is None:
        acc = set()
    if isinstance(expr, list):
        if expr and expr[0] == "read" and len(expr) > 1 and isinstance(expr[1], str):
            acc.add(expr[1])
        if expr and expr[0] == "mem_read" and len(expr) > 1 and isinstance(expr[1], str):
            acc.add(expr[1])
        for a in expr:
            _collect_reads(a, acc)
    return acc


def _memory_state_referenced(spec_module: isir.SpecModule, name: str,
                             functions: Any = None) -> bool:
    """True if any rule/property/directive text uses mem_read/mem_write on name."""
    pat = re.compile(r"\(mem_(?:read|write)\s+" + re.escape(name) + r"\b")
    texts = []
    for r in getattr(spec_module, "rule_ops", []) or []:
        texts.append(r.condition or "true")
        texts.extend(r.actions)
    for p in getattr(spec_module, "property_ops", []) or []:
        texts.append(str(getattr(p, "expression", "")))
    for d in getattr(spec_module, "directive_ops", []) or []:
        texts.append(str(getattr(d, "expression", "")))
    for text in texts:
        if functions:
            try:
                text = unfold_user_functions(text, functions)
            except Exception:
                pass
        if pat.search(str(text)):
            return True
    return False


def _generate_coq_design(spec_module: isir.SpecModule, params: Dict[str, int], diff_ops: bool = False) -> str:
    registers = [s for s in spec_module.state_ops if s.kind == "register"]
    global _MEM_SHAPES
    _MEM_SHAPES = {}
    _LOWERING_DIAGNOSTICS.clear()
    memory_states = []
    for _ms in spec_module.state_ops:
        if _ms.kind == "memory":
            _shape = _memory_shape(_ms)
            if _shape:
                memory_states.append(_ms)
                if _ENABLE_MEMORY_LOWERING:
                    # Only when the flag is on: the mem_write branch keys off
                    # _MEM_SHAPES and would reference an undeclared Reg_<mem>.
                    _MEM_SHAPES[_ms.state_name] = _shape
    functions = getattr(spec_module, "functions", None) or []
    if _ENABLE_MEMORY_LOWERING and memory_states:
        # Do not pay for unused array state: with 1024-entry arrays even an
        # unreferenced declaration made the Kōika compile time out (>300 s).
        memory_states = [
            s for s in memory_states
            if _memory_state_referenced(spec_module, s.state_name, functions)
        ]
        registers = registers + memory_states
    blackboxes = []
    for f in functions:
        name = f.get("name") if isinstance(f, dict) else getattr(f, "name", None)
        body = f.get("body") if isinstance(f, dict) else getattr(f, "body", None)
        if not name or body is not None:
            continue
        fparams = f.get("params", []) if isinstance(f, dict) else getattr(f, "params", [])
        ret = f.get("return", "bits<1>") if isinstance(f, dict) else getattr(f, "return", "bits<1>")
        param_types = [p.get("type", "bits<1>") if isinstance(p, dict) else getattr(p, "type", "bits<1>") for p in fparams]
        if len(param_types) == 1:
            blackboxes.append({"name": name, "params": param_types, "return": ret})
        else:
            logger.warning("Blackbox '%s' has %d arguments; Kōika extcall supports 1. Skipping its rules in RTL.", name, len(param_types))
    global _BLACKBOX_NAMES, _MULTIARG_BLACKBOXES, _BLACKBOX_SIGNATURES
    _BLACKBOX_NAMES = {bb["name"] for bb in blackboxes}
    _BLACKBOX_SIGNATURES = {bb["name"]: bb for bb in blackboxes}
    _MULTIARG_BLACKBOXES = {
        (f.get("name") if isinstance(f, dict) else getattr(f, "name", None))
        for f in functions
        if (f.get("body") if isinstance(f, dict) else getattr(f, "body", None)) is None
        and len((f.get("params", []) if isinstance(f, dict) else getattr(f, "params", []))) != 1
    }
    flattened_rules: List[Tuple[str, str, str, Any]] = []
    from isir.utils.rule_order import ordered_rules
    for rule in ordered_rules(spec_module):
        ridx = 0
        # Unfold user functions in the rule's condition so the Coq DSL sees only
        # primitive operators.
        condition = unfold_user_functions(rule.condition or "true", functions)
        try:
            cond_parsed = parse_sexpr(condition)
        except ExprError:
            cond_parsed = None
        if cond_parsed is not None and _has_unsupported_ops(cond_parsed, diff_ops=diff_ops):
            _op = str(_first_unsupported_op(cond_parsed))
            logger.warning(
                "MC design: dropping rule '%s' — condition uses unsupported op '%s'. "
                "The model checker runs on a REDUCED design.",
                rule.rule_name, _op)
            _LOWERING_DIAGNOSTICS.append(LoweringDiagnostic(
                design=spec_module.name, item=rule.rule_name, op=_op,
                reason="rule condition uses unsupported op"))
            continue
        for action_str in rule.actions:
            try:
                parsed = parse_sexpr(action_str)
            except ExprError:
                continue
            if isinstance(parsed, list) and len(parsed) >= 3 and parsed[0] == 'write':
                dest = parsed[1]
                if isinstance(dest, str):
                    sub = f"{rule.rule_name}_act_{ridx}"
                    expr_val = fold_constants(collapse_minmax(
                        parse_sexpr(unfold_user_functions(parsed[2], functions))))
                    # Skip memory ops and unsupported arithmetic AFTER inlining, so
                    # an unsupported op inside a user-function body is also caught.
                    if _has_unsupported_ops(expr_val, diff_ops=diff_ops):
                        _op = str(_first_unsupported_op(expr_val))
                        logger.warning(
                            "MC design: dropping write to '%s' in rule '%s' — "
                            "unsupported op '%s'. The model checker runs on a REDUCED design.",
                            dest, rule.rule_name, _op)
                        _LOWERING_DIAGNOSTICS.append(LoweringDiagnostic(
                            design=spec_module.name, item=f"{rule.rule_name}:{dest}",
                            op=_op, reason="write expression uses unsupported op"))
                        continue
                    flattened_rules.append((sub, condition, dest, expr_val))
                    ridx += 1
            elif (isinstance(parsed, list) and len(parsed) == 4
                  and parsed[0] == "mem_write" and isinstance(parsed[1], str)
                  and parsed[1] in _MEM_SHAPES):
                dest = parsed[1]
                sub = f"{rule.rule_name}_memact_{ridx}"
                idx_val = parse_sexpr(unfold_user_functions(parsed[2], functions))
                data_val = parse_sexpr(unfold_user_functions(parsed[3], functions))
                if (_has_unsupported_ops(idx_val, diff_ops=diff_ops)
                        or _has_unsupported_ops(data_val, diff_ops=diff_ops)):
                    _op = str(_first_unsupported_op(idx_val)
                              or _first_unsupported_op(data_val))
                    logger.warning(
                        "MC design: dropping mem_write to '%s' in rule '%s' — "
                        "unsupported index/data expression.", dest, rule.rule_name)
                    _LOWERING_DIAGNOSTICS.append(LoweringDiagnostic(
                        design=spec_module.name, item=f"{rule.rule_name}:{dest}",
                        op=_op, reason="mem_write index/data expression uses unsupported op"))
                    continue
                flattened_rules.append(
                    (sub, condition, dest, ["memwrite", dest, idx_val, data_val]))
                ridx += 1

    # Merge multiple writes to the same register into ONE sub-rule with a nested
    # `ite` (last writer wins).  The Kōika `|>` scheduler drops the second write
    # to a register, so a register written by two rules would lose all but the
    # first write.  Merging keeps the observable semantics: later rules override
    # earlier ones when both fire.
    _by_dest: Dict[str, List[Tuple[str, Any]]] = {}
    for _sub, _cond, dest, expr_val in flattened_rules:
        _by_dest.setdefault(dest, []).append((_cond, expr_val))
    flattened_rules = []
    for dest, writes in _by_dest.items():
        merged_expr: Any = ["read", dest]
        # Forward order: the LAST writer becomes the OUTER ite (highest priority),
        # matching the ISIR "last write wins" semantics.
        for cond, expr_val in writes:
            merged_expr = ["ite", parse_sexpr(cond), expr_val, merged_expr]
        flattened_rules.append((f"{dest}_merged", "true", dest, merged_expr))

    # Topologically sort the merged writes so a register is written AFTER every
    # register that READS it.  The single {{ ...; ... }} action composes writes
    # sequentially, so a writer must come after its readers: then each reader
    # still sees the cycle-old value, matching the ISIR `parallel` schedule.
    _dest_set = {dest for _, _, dest, _ in flattened_rules}
    _reads = {dest: (_collect_reads(expr) & _dest_set) for _, _, dest, expr in flattened_rules}
    # _deps[X] = the destinations that READ X (X's write must come after them).
    _deps = {d: set() for d in _dest_set}
    for d in _dest_set:
        for r in _reads[d]:
            if r in _deps:
                _deps[r].add(d)
    _order: List[str] = []
    _avail = [d for d in _dest_set if not _deps[d]]
    while _avail:
        d = _avail.pop()
        _order.append(d)
        for other in _dest_set:
            if d in _deps[other]:
                _deps[other].discard(d)
                if not _deps[other]:
                    _avail.append(other)
    # Fallback for any cycle (shouldn't happen): keep original order.
    for d in _dest_set:
        if d not in _order:
            _order.append(d)
    _by_name = {dest: (name, "true", dest, expr) for name, _, dest, expr in flattened_rules}
    flattened_rules = [_by_name[d] for d in _order]

    lines = [
        "Require Import Koika.Frontend.",
        "Require Import Koika.Interop.",
        "Require Import Koika.ExtractionSetup.",
        "",
        "Set Primitive Projections.",
        "Set Printing Width 160.",
        ""
    ]

    lines.append("Inductive reg_t :=")
    for r in registers:
        lines.append(f"  | {_reg_ctor(r.state_name)}")
    if not registers:
        lines.append("  | Dummy")
    lines.append(".\n")

    lines.append("Definition RegT (reg : reg_t) : type := match reg with")
    reg_widths = {}
    for r in registers:
        if r.kind == "memory":
            ew, dp = _MEM_SHAPES[r.state_name]
            reg_widths[_reg_ctor(r.state_name)] = ew * dp
            lines.append(f"  | {_reg_ctor(r.state_name)} => bits_t {ew * dp}")
        else:
            # Resolve parameters before computing width
            resolved_type = _resolve_type(r.data_type, params)
            w = _safe_width(resolved_type)
            reg_widths[_reg_ctor(r.state_name)] = w
            lines.append(f"  | {_reg_ctor(r.state_name)} => bits_t {w}")
    if not registers:
        lines.append("  | Dummy => bits_t 32")
    lines.append("  end.\n")

    global _LAST_LOWERED_RULE_COUNT
    _LAST_LOWERED_RULE_COUNT = len(flattened_rules)
    lines.append("Inductive rule_name_t :=")
    if flattened_rules:
        lines.append("  | Step_merged")
    else:
        lines.append("  | Dummy_rule")
    lines.append(".\n")

    if blackboxes:
        lines.append("Inductive ext_fn_t :=")
        for bb in blackboxes:
            lines.append(f"  | {_capitalize(bb['name'])}")
        lines.append(".\n")
        lines.append("Definition Sigma (fn : ext_fn_t) : ExternalSignature := match fn with")
        for bb in blackboxes:
            arg_types = [f"bits_t {_safe_width(t)}" for t in bb["params"]]
            ret_type = f"bits_t {_safe_width(bb['return'])}"
            sig = " ~> ".join(arg_types + [ret_type]) if arg_types else ret_type
            lines.append(f"  | {_capitalize(bb['name'])} => {{$ {sig} $}}")
        lines.append("  end.\n")
        lines.append("Definition sim_ext_fn_specs (fn : ext_fn_t) := match fn with")
        for bb in blackboxes:
            lines.append(f"  | {_capitalize(bb['name'])} => {{| efs_name := \"{bb['name']}\"; efs_method := false |}}")
        lines.append("  end.\n")
    else:
        lines.append("Definition ext_fn_t := empty_ext_fn_t.")
        lines.append("Definition Sigma := empty_Sigma.\n")

    lines.append("Definition urules (rl : rule_name_t) : uaction reg_t ext_fn_t := match rl with")
    if flattened_rules:
        # One combined rule performs every register write in topologically sorted
        # order (readers before writers).  A single {{ ...; ...; ... }} action
        # avoids the Kōika `|>` scheduler's read-after-write hazard, which dropped
        # a write whenever the register was read by an earlier rule.
        actions = []
        for rname, condition, dest, expr_val in flattened_rules:
            target_width = reg_widths.get(_reg_ctor(dest), 32)
            coq_expr = _coq_bits_expr(expr_val, reg_widths, target_width)
            cap_dest = _reg_ctor(dest)
            actions.append(f"write0({cap_dest}, {coq_expr})")
        lines.append(f"  | Step_merged => {_merged_action(actions)}")
    else:
        if registers:
            first_reg = _reg_ctor(registers[0].state_name)
            lines.append(f"  | Dummy_rule => {{{{ write0({first_reg}, read0({first_reg})) }}}}")
        else:
            lines.append("  | Dummy_rule => {{ write0(Dummy, read0(Dummy)) }}")
    lines.append("  end.\n")

    lines.append("Definition rules := tc_rules RegT Sigma urules.\n")

    lines.append("Definition initial_r (reg : reg_t) : RegT reg := match reg return RegT reg with")
    for r in registers:
        if r.kind == "memory":
            lines.append(f"  | {_reg_ctor(r.state_name)} => (value_of_bits (Bits.zero))")
            continue
        init_val = r.initial if r.initial is not None else (0 if r.data_type != "bool" else False)
        w = reg_widths[_reg_ctor(r.state_name)]
        if isinstance(init_val, bool):
            val_int = 1 if init_val else 0
        else:
            val_int = int(init_val)
        if val_int < 0:
            # Negative initials are emitted as their two's-complement bit
            # pattern (identical to the RTL reset value) — `Bits.of_nat` cannot
            # take a negative literal.
            val_int &= (1 << w) - 1
        coq_val = f"(Bits.of_nat {w} {val_int})"
        lines.append(f"  | {_reg_ctor(r.state_name)} => {coq_val}")
    if not registers:
        lines.append("  | Dummy => (Bits.of_nat 32 0)")
    lines.append("  end.\n")

    lines.append("Definition is_external (_ : rule_name_t) := false.\n")

    if flattened_rules:
        sched_expr = "Step_merged |> done"
    else:
        sched_expr = "done"

    lines.append("Definition package :=")
    lines.append("  {|")
    lines.append("    ip_koika := {|")
    lines.append("      koika_reg_types := RegT;")
    lines.append("      koika_reg_init reg := initial_r reg;")
    lines.append("      koika_ext_fn_types := Sigma;")
    lines.append("      koika_rules := rules;")
    lines.append("      koika_rule_external := is_external;")
    lines.append(f"      koika_scheduler := ({sched_expr});")
    lines.append(f"      koika_module_name := \"{spec_module.name}\"")
    lines.append("    |};")
    sim_spec = "sim_ext_fn_specs" if blackboxes else "empty_ext_fn_props"
    lines.append(f"    ip_sim := {{| sp_ext_fn_specs := {sim_spec}; sp_prelude := None |}};")
    if blackboxes:
        lines.append("    ip_verilog := Build_verilog_package_t (fun (x : ext_fn_t) => match x with")
        for bb in blackboxes:
            lines.append(f"      | {_capitalize(bb['name'])} => {{| efr_name := \"{bb['name']}\"; efr_internal := true |}}")
        lines.append("      end)")
    else:
        lines.append("    ip_verilog := Build_verilog_package_t (fun (x : ext_fn_t) => match x with end)")
    lines.append("  |}.\n")

    lines.append(f"Definition prog := Interop.Backends.register package.")
    lines.append(f"Extraction \"{spec_module.name}.ml\" prog.")

    return "\n".join(lines) + "\n"


def _infer_expr_width(expr: Any, reg_widths: dict) -> int:
    if isinstance(expr, str):
        return reg_widths.get(_reg_ctor(expr), 32)
    if isinstance(expr, int):
        # Integer literals carry their own bit_length; otherwise a wide
        # constant next to a narrow register truncates to the register's
        # width and silently loses the high bits.
        return max(1, expr.bit_length())
    if isinstance(expr, bool):
        return 1
    if isinstance(expr, list) and len(expr) > 0:
        op = expr[0]
        if op == 'read' and len(expr) > 1:
            return reg_widths.get(_reg_ctor(expr[1]), 32)
        if op == 'mem_read' and len(expr) > 2:
            return _MEM_SHAPES.get(expr[1], (32, 0))[0]
        if op == 'memwrite' and len(expr) > 3:
            ew, dp = _MEM_SHAPES.get(expr[1], (32, 1))
            return ew * dp
        if op in ('shl', 'lshift', 'shr', 'rshift', 'ashr') and len(expr) > 2:
            return _infer_expr_width(expr[1], reg_widths)
        if op == 'concat' and len(expr) > 2:
            _hw = _infer_expr_width(expr[1], reg_widths)
            _lw = expr[3] if len(expr) > 3 and isinstance(expr[3], int) else 8
            return _hw + _lw
        if op in ('add', 'sub', 'and', 'or', 'xor', 'band', 'bor', 'land', 'lor', 'not', 'ite', 'min', 'max'):
            ws = [_infer_expr_width(arg, reg_widths) for arg in expr[1:]]
            if ws:
                # The operand width is the MAX over the operands (a wide
                # literal next to a narrow register must widen the operation,
                # not truncate the literal).
                return max(ws)
        if op == 'slice' and len(expr) > 3:
            try:
                # (slice subject high low): width = high - low + 1
                return int(expr[2]) - int(expr[3]) + 1
            except (ValueError, TypeError):
                pass
    return 32


def _packed_mem_offset(idx_off: str, ew: int, offw: int) -> str:
    """Compute idx_off * ew at width offw using shift-and-add only.

    A Kōika multiply widens the result, which then fails the offset-width
    requirement of UIndexedSlice.  Left shifts preserve width, so decompose the
    constant element width into powers of two and add the shifted terms.
    """
    terms = []
    for bit in range(ew.bit_length()):
        if (ew >> bit) & 1:
            if bit == 0:
                terms.append(idx_off)
            else:
                terms.append(f"({idx_off} << |{offw}`d{bit}|)")
    if len(terms) == 1:
        return terms[0]
    return "(" + " + ".join(terms) + ")"


def _coq_bits_expr(expr, reg_widths: dict, current_width: int) -> str:
    if isinstance(expr, bool):
        val = 1 if expr else 0
        return f"|{current_width}`d{val}|"
    if isinstance(expr, int):
        if expr < 0:
            # Negative literals are two's-complement bit patterns at the
            # current width (matches the RTL semantics).
            expr &= (1 << current_width) - 1
        return f"|{current_width}`d{expr}|"
    if isinstance(expr, str):
        name = _reg_ctor(expr)
        rw = reg_widths.get(name, 32)
        if rw == current_width:
            return f"read0({name})"
        if rw < current_width:
            return f"zeroExtend(read0({name}), {current_width})"
        raise ExprError(
            f"Register '{expr}' ({rw} bits) read in a narrower "
            f"{current_width}-bit context")

    if not isinstance(expr, list) or len(expr) == 0:
        return str(expr)

    op = expr[0]
    args = expr[1:]

    if op == 'read':
        name = _reg_ctor(args[0])
        rw = reg_widths.get(name, 32)
        if rw == current_width:
            return f"read0({name})"
        if rw < current_width:
            return f"zeroExtend(read0({name}), {current_width})"
        raise ExprError(
            f"Register '{args[0]}' ({rw} bits) read in a narrower "
            f"{current_width}-bit context")

    if op == 'concat' and len(args) in (2, 3):
        hw = _infer_expr_width(args[0], reg_widths)
        lw = args[2] if len(args) == 3 else 8
        h = _coq_bits_expr(args[0], reg_widths, hw)
        l = _coq_bits_expr(args[1], reg_widths, lw)
        body = f"({h} ++ {l})"
        if hw + lw == current_width:
            return body
        if hw + lw < current_width:
            return f"zeroExtend({body}, {current_width})"
        raise ExprError(
            f"concat ({hw + lw} bits) in a narrower {current_width}-bit context")

    if op in ('shl', 'lshift', 'shr', 'rshift', 'ashr'):
        w = _infer_expr_width(args[0], reg_widths)
        if w == 32:
            w = current_width
        w = min(w, current_width)
        a = _coq_bits_expr(args[0], reg_widths, w)
        b = _coq_bits_expr(args[1], reg_widths, w)
        sym = ('<<' if op in ('shl', 'lshift')
               else ('>>' if op in ('shr', 'rshift') else '>>>'))
        body = f"({a} {sym} {b})"
        return f"zeroExtend({body}, {current_width})" if w < current_width else body

    if op in ('add', 'sub'):
        sym = {'add': '+', 'sub': '-'}[op]
        op_w = _infer_expr_width(expr, reg_widths)
        # `+`/`-` wrap to the operand width; clamp operands to the enclosing
        # width so a widened accumulator cannot overflow a narrower register
        # write ((a + b) mod 2^w == (a mod 2^w + b mod 2^w) mod 2^w).
        w = min(op_w, current_width)
        body = f"({_coq_bits_expr(args[0], reg_widths, w)} {sym} {_coq_bits_expr(args[1], reg_widths, w)})"
        if w < current_width:
            # `zeroExtend(a, b)` extends `a` to *target* width `b`.
            return f"zeroExtend({body}, {current_width})"
        return body

    if op in ('min', 'max'):
        a = _coq_bits_expr(args[0], reg_widths, current_width)
        b = _coq_bits_expr(args[1], reg_widths, current_width)
        # Kōika's frontend has no C ternary; use its `if ... then ... else`.
        # `let`-bind the operands so a nested min/max chain does not textually
        # duplicate sub-expressions (which blows up the RTL exponentially).
        if op == 'min':
            return f"(let x := {a} in let y := {b} in (if x < y then x else y))"
        return f"(let x := {a} in let y := {b} in (if y < x then x else y))"
    
    elif op in ('and', 'band', 'land', 'or', 'bor', 'lor', 'not', 'xor'):
        op_width = _infer_expr_width(expr, reg_widths)
        if op_width == 32:
            op_width = current_width
        op_width = min(op_width, current_width)

        if op == 'not':
            result = f"(! {_coq_bits_expr(args[0], reg_widths, op_width)})"
            return f"zeroExtend({result}, {current_width})" if op_width < current_width else result
        sym = '^' if op == 'xor' else ('&&' if op in ('and', 'band', 'land') else '||')
        parts = [_coq_bits_expr(a, reg_widths, op_width) for a in args]
        result = "(" + f" {sym} ".join(parts) + ")"
        return f"zeroExtend({result}, {current_width})" if op_width < current_width else result
        
    elif op in ('eq', 'neq', 'gt', 'lt', 'gte', 'lte', 'le', 'ge'):
        w0 = _infer_expr_width(args[0], reg_widths)
        w1 = _infer_expr_width(args[1], reg_widths)
        # An integer literal wider than the operand must widen the comparison so
        # it isn't truncated (e.g. `ge (add x y) 256` needs 9 bits, not 8).
        if isinstance(args[0], int):
            w0 = max(1, args[0].bit_length())
        if isinstance(args[1], int):
            w1 = max(1, args[1].bit_length())
        operand_width = max(w0, w1)
            
        a = _coq_bits_expr(args[0], reg_widths, operand_width)
        b = _coq_bits_expr(args[1], reg_widths, operand_width)
        
        if op == 'eq':
            return f"({a} == {b})"
        elif op == 'neq':
            return f"({a} != {b})"
        elif op == 'gt':
            return f"({b} < {a})"
        elif op == 'lt':
            return f"({a} < {b})"
        elif op in ('gte', 'ge'):
            return f"(! ({a} < {b}))"
        elif op in ('lte', 'le'):
            return f"(! ({b} < {a}))"
            
    elif op == 'ite':
        cond = _coq_bits_expr(args[0], reg_widths, 1)
        t_val = _coq_bits_expr(args[1], reg_widths, current_width)
        f_val = _coq_bits_expr(args[2], reg_widths, current_width)
        return f"(if {cond} then {t_val} else {f_val})"
        
    elif op in _BLACKBOX_NAMES:
        arg_coq = " ".join(_coq_bits_expr(a, reg_widths, current_width) for a in args)
        sig = _BLACKBOX_SIGNATURES.get(op, {})
        ret_raw = sig.get("return", "bits<1>")
        try:
            rw = _safe_width(_resolve_type(str(ret_raw), {}))
        except Exception:
            rw = 1
        if rw > current_width:
            # The Kōika DSL has no truncation primitive; a blackbox returning
            # wider than the enclosing register write cannot be emitted here.
            raise ExprError(
                f"Blackbox '{op}' returns {rw} bits in a {current_width}-bit "
                "context — unsupported by the Kōika DSL (use the sat route)")
        call = f"extcall {_capitalize(op)}({arg_coq})"
        return f"zeroExtend({call}, {current_width})" if rw < current_width else call

    elif op == 'slice':
        if len(args) != 3:
            raise ExprError(f"slice expects 3 args, got {len(args)}")
        try:
            hi = int(args[1]); lo = int(args[2])
        except (TypeError, ValueError):
            raise ExprError(f"slice bounds must be integer literals: {args[1:]}")
        w = hi - lo + 1
        if w <= 0:
            raise ExprError(f"invalid slice width {w}")
        src_w = _infer_expr_width(args[0], reg_widths)
        src = _coq_bits_expr(args[0], reg_widths, src_w)
        off = _coq_bits_expr(lo, reg_widths, max(1, (src_w - 1).bit_length()))
        if w < current_width:
            return f"zeroExtend(({src} [ {off} :+ {w} ]), {current_width})"
        if w == current_width:
            return f"({src} [ {off} :+ {w} ])"
        return f"({src} [ {off} :+ {current_width} ])"

    elif op == 'mod':
        if len(args) == 2 and isinstance(args[1], int) and args[1] > 0 and (args[1] & (args[1] - 1)) == 0:
            m = int(args[1]); w = max(1, m.bit_length() - 1)
            src_w = _infer_expr_width(args[0], reg_widths)
            src = _coq_bits_expr(args[0], reg_widths, src_w)
            off = _coq_bits_expr(0, reg_widths, max(1, (src_w - 1).bit_length()))
            res = f"({src} [ {off} :+ {w} ])"
            if w < current_width:
                return f"zeroExtend({res}, {current_width})"
            if w == current_width:
                return res
            return f"({src} [ {off} :+ {current_width} ])"
        raise ExprError(f"Unsupported mod divisor: {args[1:]}")

    elif op == 'mem_read' and len(args) == 2:
        mem, idx = args
        ew, dp = _MEM_SHAPES[mem]
        iw = max(1, _infer_expr_width(idx, reg_widths))
        idx_coq = _coq_bits_expr(idx, reg_widths, iw)
        total = ew * dp
        offw = max(1, (total - 1).bit_length())
        if iw == offw:
            idx_off = idx_coq
        elif iw < offw:
            idx_off = f"zeroExtend({idx_coq}, {offw})"
        else:
            _slw = iw.bit_length() - 1  # Koika IndexedSlice offset: bits_t (log2 iw)
            idx_off = f"({idx_coq} [ |{_slw}`d0| :+ {offw} ])"
        off = idx_off if ew == 1 else _packed_mem_offset(idx_off, ew, offw)
        expr_coq = f"(read0({_reg_ctor(mem)}) [ {off} :+ {ew} ])"
        if ew == current_width:
            return expr_coq
        if ew < current_width:
            return f"zeroExtend({expr_coq}, {current_width})"
        raise ExprError(
            f"memory '{mem}' element ({ew} bits) read in a wider "
            f"{current_width}-bit context")

    elif op == 'memwrite' and len(args) == 3:
        mem, idx, val = args
        ew, dp = _MEM_SHAPES[mem]
        iw = max(1, _infer_expr_width(idx, reg_widths))
        idx_coq = _coq_bits_expr(idx, reg_widths, iw)
        val_coq = _coq_bits_expr(val, reg_widths, ew)
        total = ew * dp
        offw = max(1, (total - 1).bit_length())
        if iw == offw:
            idx_off = idx_coq
        elif iw < offw:
            idx_off = f"zeroExtend({idx_coq}, {offw})"
        else:
            _slw = iw.bit_length() - 1  # Koika IndexedSlice offset: bits_t (log2 iw)
            idx_off = f"({idx_coq} [ |{_slw}`d0| :+ {offw} ])"
        off = idx_off if ew == 1 else _packed_mem_offset(idx_off, ew, offw)
        base = f"read0({_reg_ctor(mem)})"
        mask = _coq_bits_expr((1 << ew) - 1, reg_widths, total)
        val_ext = val_coq if ew == total else f"zeroExtend({val_coq}, {total})"
        # Kōika shifts require equal operand widths: widen the offset to total.
        off_t = off if offw == total else f"zeroExtend({off}, {total})"
        # Clear the field (AND with the inverted field mask) then OR the value.
        cleared = f"({base} && (! ({mask} << {off_t})))"
        return f"({cleared} || ({val_ext} << {off_t}))"

    elif op in ('slice', 'mul', 'mul_full'):
        raise ExprError(f"Unsupported operator (should have been skipped): {op}")

    else:
        raise ExprError(f"Unsupported operator in Coq DSL: {op}")
