
# src/isir/verification/refinement_miter.py
# 
# Generic refinement-miter generator (capability: refinement_contract).
# 
# Given an ISIR spec and a candidate RTL with the same interface, build a
# Verilog miter that instantiates the direct-lowered spec RTL and the candidate,
# exposes their register state via observation ports, and asserts state/output
# equality after a boot period.  `prove_refinement` checks the miter with
# sby (k-induction) — a proof over all states/inputs, not a bounded trace.
# 
# Requires the candidate to follow the direct lowering's signal naming.

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Optional
from isir.lowering.isir_to_rtl_direct import _width_of, _parse_type


@dataclass
class RefinementMiterResult:
    status: str = "error"          # proved | disproved | error
    miter_path: str = ""
    message: str = ""
    compared: List[str] = field(default_factory=list)
    memory_observation: str = "none"

    def to_dict(self) -> dict:
        return {
            "capability": "refinement_contract",
            "status": self.status,
            "miter_path": self.miter_path,
            "message": self.message,
            "compared": self.compared,
            "memory_observation": self.memory_observation,
        }



def _driven_outputs(spec_module) -> List[str]:
    """Outputs a rule writes (`(write <output> ...)`) — driven by the direct RTL."""
    from isir.utils.expr import parse_sexpr

    outs = {o.name for o in getattr(spec_module, "outputs", []) or []}
    driven = set()
    for r in getattr(spec_module, "rule_ops", []) or []:
        for a in getattr(r, "actions", []) or []:
            try:
                e = parse_sexpr(a)
            except Exception:
                continue
            if (isinstance(e, list) and len(e) == 3 and e[0] == "write"
                    and isinstance(e[1], str) and e[1] in outs):
                driven.add(e[1])
    return sorted(driven)


def _expose_signals(text: str, modname: str, signals: List[str],
                    widths: dict, source_names=None, memories=None) -> str:
    """Add `__obs_<name>` output ports and assigns for internal state signals.

    Memories are exposed as one flattened observation vector `__obs_<mem>`.
    """
    memories = memories or []
    m = re.search(r"module\s+" + re.escape(modname) + r"\s*\(", text)
    if not m:
        raise ValueError(f"module {modname} not found in RTL")
    start = m.end()
    end = text.find(");", start)
    if end == -1:
        raise ValueError(f"module {modname} port list not closed")
    entries = [e.strip() for e in text[start:end].split(",") if e.strip()]
    for name in signals:
        w = widths.get(name, 1)
        decl = f"[{w - 1}:0] " if w > 1 else ""
        entries.append(f"output logic {decl}__obs_{name}")
    for name, w, depth in memories:
        entries.append(f"output logic [{w * depth - 1}:0] __obs_{name}")
    new_ports = ",\n".join("  " + e for e in entries)
    text = text[:start] + "\n" + new_ports + "\n" + text[end:]

    idx = text.rfind("endmodule")
    source_names = source_names or {}
    assigns = "".join(
        f"  assign __obs_{name} = {source_names.get(name, name)};\n" for name in signals)
    for name, w, depth in memories:
        src = source_names.get(name, name)
        cells = ", ".join(f"{src}[{i}]" for i in reversed(range(depth)))
        assigns += f"  assign __obs_{name} = {{{cells}}};\n"
    return text[:idx] + assigns + text[idx:]


def build_refinement_miter(spec_module, candidate_rtl_path, out_dir,
                           spec_rtl_path=None,
                           miter_name: str = "refinement_miter",
                           candidate_state_names=None) -> Path:
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    design = spec_module.name

    if spec_rtl_path is None:
        from isir.lowering.isir_to_rtl_direct import emit as direct_emit
        rtl, _ = direct_emit(spec_module, out_dir, policy="sim")
        spec_rtl_path = Path(rtl)

    spec_text = Path(spec_rtl_path).read_text()
    cand_text = Path(candidate_rtl_path).read_text()

    spec_mod = design + "_spec"
    cand_mod = design + "_cand"
    spec_text = re.sub(r"\b" + re.escape(design) + r"\b", spec_mod, spec_text)
    cand_text = re.sub(r"\b" + re.escape(design) + r"\b", cand_mod, cand_text)

    states = [s.state_name for s in spec_module.state_ops
              if getattr(s, "kind", "") == "register"]
    widths = {s.state_name: _width_of(s.data_type) for s in spec_module.state_ops
              if getattr(s, "kind", "") == "register"}
    mems = []
    for _st in spec_module.state_ops:
        if getattr(_st, "kind", "") == "memory":
            _k, _w, _d = _parse_type(_st.data_type)
            mems.append((_st.state_name, _w or 1, _d or 1))
    spec_text = _expose_signals(spec_text, spec_mod, states, widths, memories=mems)
    cand_text = _expose_signals(cand_text, cand_mod, states, widths,
                                source_names=candidate_state_names, memories=mems)

    clk = spec_module.clocks[0]["name"] if spec_module.clocks else "clk"
    rst = spec_module.resets[0]["name"] if spec_module.resets else None
    rst_high = (spec_module.resets[0].get("polarity", "active_high") == "active_high") if rst else True

    # Compare rule-driven outputs too.  Outputs that no rule writes are dead
    # (the direct lowering leaves them undriven by design) and are skipped.
    outputs = [o for o in _driven_outputs(spec_module) if o not in set(states)]
    wires = {}
    for name in states:
        wires["s_" + name] = f"w_s_{name}"
        wires["c_" + name] = f"w_c_{name}"
    for name, w, depth in mems:
        wires["s_" + name] = f"mw_s_{name}"
        wires["c_" + name] = f"mw_c_{name}"
    for name in outputs:
        wires["s_" + name] = f"ow_s_{name}"
        wires["c_" + name] = f"ow_c_{name}"

    lines = [f"module {miter_name} ("]
    ports = [f"  input logic {clk}"]
    if rst:
        ports.append(f"  input logic {rst}")
    for inp in spec_module.inputs:
        w = _width_of(inp.data_type)
        ports.append(f"  input logic [{w - 1}:0] {inp.name}" if w > 1
                     else f"  input logic {inp.name}")
    lines.append(",\n".join(ports))
    lines.append(");")

    for prefix in ("s", "c"):
        for name, w, depth in mems:
            lines.append(f"  logic [{w * depth - 1}:0] {wires[prefix + '_' + name]};")
        for name in states:
            w = widths.get(name, 1)
            decl = f"[{w - 1}:0] " if w > 1 else ""
            lines.append(f"  logic {decl}{wires[prefix + '_' + name]};")
        for name in outputs:
            lines.append(f"  logic {wires[prefix + '_' + name]};")

    conns = [f".{clk}({clk})"]
    if rst:
        conns.append(f".{rst}({rst})")
    for inp in spec_module.inputs:
        conns.append(f".{inp.name}({inp.name})")
    for name in states:
        conns.append(f".__obs_{name}({wires['s_' + name]})")
    for name, _w, _d in mems:
        conns.append(f".__obs_{name}({wires['s_' + name]})")
    for name in outputs:
        conns.append(f".{name}({wires['s_' + name]})")
    lines.append(f"  {spec_mod} u_spec ({', '.join(conns)});")

    conns = [f".{clk}({clk})"]
    if rst:
        conns.append(f".{rst}({rst})")
    for inp in spec_module.inputs:
        conns.append(f".{inp.name}({inp.name})")
    for name in states:
        conns.append(f".__obs_{name}({wires['c_' + name]})")
    for name, _w, _d in mems:
        conns.append(f".__obs_{name}({wires['c_' + name]})")
    for name in outputs:
        conns.append(f".{name}({wires['c_' + name]})")
    lines.append(f"  {cand_mod} u_cand ({', '.join(conns)});")

    compared = states + [n for n, _w, _d in mems] + outputs
    assert_expr = " && ".join(
        f"({wires['s_' + n]} == {wires['c_' + n]})" for n in compared)

    # Boot: an init-valued counter assumes reset for the first two cycles so
    # both register sets start from their reset values; then assert equality.
    lines.append("  logic [1:0] boot = 2'd0;")
    lines.append(f"  always @(posedge {clk}) begin")
    if rst:
        lines.append("    if (boot < 2) begin")
        lines.append(f"      assume ({'' if rst_high else '!'}{rst});")
        lines.append("      boot <= boot + 1;")
        lines.append("    end else begin")
        lines.append(f"      assert ({assert_expr});")
        lines.append("    end")
    else:
        lines.append(f"    assert ({assert_expr});")
    lines.append("  end")
    lines.append("endmodule")

    text = spec_text + "\n\n" + cand_text + "\n\n" + "\n".join(lines) + "\n"
    miter_path = out_dir / f"{miter_name}.v"
    miter_path.write_text(text)
    return miter_path


def prove_refinement(spec_module, candidate_rtl_path, out_dir,
                     spec_rtl_path=None, engine: str = "induction",
                     depth: Optional[int] = None,
                     candidate_state_names=None) -> RefinementMiterResult:
    """Build and formally check the refinement miter."""
    from isir.verification.model_checker import (
        run_model_check, run_ic3_model_check, resolve_ic3_backend,
    )

    # The miter's invariant is inductive after the two-cycle boot; a deep BMC
    # base case is unnecessary and (with memories) expensive.  run_model_check
    # would otherwise pick the generic ic3_max_steps (1000).
    if depth is None:
        depth = 5

    miter_path = build_refinement_miter(spec_module, candidate_rtl_path, out_dir,
                                        spec_rtl_path=spec_rtl_path,
                                        candidate_state_names=candidate_state_names)
    caps = [s.state_name for s in spec_module.state_ops
            if getattr(s, "kind", "") == "register"]
    caps += [o for o in _driven_outputs(spec_module) if o not in set(caps)]
    mems = [s.state_name for s in spec_module.state_ops
            if getattr(s, "kind", "") == "memory"]
    caps += [m for m in mems if m not in set(caps)]
    try:
        # The miter with engine="induction" uses the selected IC3 backend
        # (verification.ic3_backend, default ric3); other engines unchanged.
        if engine in ("induction", "ic3"):
            res = run_ic3_model_check(
                rtl_path=miter_path, top_module="refinement_miter",
                backend=resolve_ic3_backend(), depth=depth)
        else:
            res = run_model_check(rtl_path=miter_path, assertions_path=None,
                                  top_module="refinement_miter", engine=engine,
                                  depth=depth)
    except Exception as e:  # noqa: BLE001
        return RefinementMiterResult(status="error", miter_path=str(miter_path),
                                     message=str(e)[:300], compared=caps,
                                     memory_observation="observed" if mems else "none")
    status = res.get("status", "error")
    mapped = "proved" if status == "proved" else (
        "disproved" if status in ("disproved", "failed") else "error")
    return RefinementMiterResult(
        status=mapped, miter_path=str(miter_path),
        message=str(res.get("error") or "")[:300], compared=caps,
        memory_observation="observed" if mems else "none")
