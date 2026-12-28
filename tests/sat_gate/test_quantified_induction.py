# tests/sat_gate/test_quantified_induction.py

import shutil
import pytest
from isir.utils.expr import parse_sexpr

SPEC = """\
# Supplemental LLC evict-ownership SWMR cross contract (abstract).
# Joins the tables contract with the NVL=19 dirty-victim holders (tag/set
# decomposed) and adds the per-way reservation shadow (dresv) that the MSHR
# way reservation provides in the RTL: while a miss is in flight, the victim
# way still holds the stale dirty line in the tag array but is reserved
# (unusable), and the dirty line's logical owner is the parking holder. At the
# refill commit the way is overwritten, the reservation clears, and the holder
# of the victim line is freed (the RTL vdone->rcomm handoff). Dirty fills are
# guarded so no holder still owns the newly written line. Abstract contract;
# the controller-side guards (fill never duplicates a tag, MSHR line
# uniqueness, vdone-before-rcomm) are proven separately.

isir_version: "0.1"
module:
  name: evict_ownership
  clocks:
    - name: clk
      edge: posedge
  resets:
    - name: rst_n
      polarity: active_low
      async: false
      affects: all
  inputs:
    - name: fw_en
      direction: input
      type: bool
    - name: fw_line
      direction: input
      type: "bits<16>"
    - name: fw_tag
      direction: input
      type: "bits<14>"
    - name: fw_dirty
      direction: input
      type: "bits<1>"
    - name: fw_free_slot
      direction: input
      type: "bits<5>"
    - name: tk_en
      direction: input
      type: bool
    - name: tk_way
      direction: input
      type: "bits<16>"
    - name: tk_slot
      direction: input
      type: "bits<5>"
    - name: st_dirty_en
      direction: input
      type: bool
    - name: st_dirty_line
      direction: input
      type: "bits<16>"
    - name: chk_i
      direction: input
      type: "bits<16>"
    - name: chk_j
      direction: input
      type: "bits<16>"
    - name: chk_h
      direction: input
      type: "bits<5>"
  state:
    - name: dvalid
      kind: memory
      type:
        type: memory
        elem: "bits<1>"
        depth: 65536
    - name: ddirty
      kind: memory
      type:
        type: memory
        elem: "bits<1>"
        depth: 65536
    - name: dtag
      kind: memory
      type:
        type: memory
        elem: "bits<14>"
        depth: 65536
    - name: dresv
      kind: memory
      type:
        type: memory
        elem: "bits<1>"
        depth: 65536
    - name: hvalid
      kind: memory
      type:
        type: memory
        elem: "bits<1>"
        depth: 19
    - name: htag
      kind: memory
      type:
        type: memory
        elem: "bits<14>"
        depth: 19
    - name: hset
      kind: memory
      type:
        type: memory
        elem: "bits<12>"
        depth: 19
  rules:
    - name: fill
      condition: (and fw_en (and (implies (and (neq (add (mul (slice fw_line 15 4) 16) 0) fw_line) (eq (mem_read dvalid (add (mul (slice fw_line 15 4) 16) 0)) 1)) (neq (mem_read dtag (add (mul (slice fw_line 15 4) 16) 0)) fw_tag)) (implies (and (neq (add (mul (slice fw_line 15 4) 16) 1) fw_line) (eq (mem_read dvalid (add (mul (slice fw_line 15 4) 16) 1)) 1)) (neq (mem_read dtag (add (mul (slice fw_line 15 4) 16) 1)) fw_tag)) (implies (and (neq (add (mul (slice fw_line 15 4) 16) 2) fw_line) (eq (mem_read dvalid (add (mul (slice fw_line 15 4) 16) 2)) 1)) (neq (mem_read dtag (add (mul (slice fw_line 15 4) 16) 2)) fw_tag)) (implies (and (neq (add (mul (slice fw_line 15 4) 16) 3) fw_line) (eq (mem_read dvalid (add (mul (slice fw_line 15 4) 16) 3)) 1)) (neq (mem_read dtag (add (mul (slice fw_line 15 4) 16) 3)) fw_tag)) (implies (and (neq (add (mul (slice fw_line 15 4) 16) 4) fw_line) (eq (mem_read dvalid (add (mul (slice fw_line 15 4) 16) 4)) 1)) (neq (mem_read dtag (add (mul (slice fw_line 15 4) 16) 4)) fw_tag)) (implies (and (neq (add (mul (slice fw_line 15 4) 16) 5) fw_line) (eq (mem_read dvalid (add (mul (slice fw_line 15 4) 16) 5)) 1)) (neq (mem_read dtag (add (mul (slice fw_line 15 4) 16) 5)) fw_tag)) (implies (and (neq (add (mul (slice fw_line 15 4) 16) 6) fw_line) (eq (mem_read dvalid (add (mul (slice fw_line 15 4) 16) 6)) 1)) (neq (mem_read dtag (add (mul (slice fw_line 15 4) 16) 6)) fw_tag)) (implies (and (neq (add (mul (slice fw_line 15 4) 16) 7) fw_line) (eq (mem_read dvalid (add (mul (slice fw_line 15 4) 16) 7)) 1)) (neq (mem_read dtag (add (mul (slice fw_line 15 4) 16) 7)) fw_tag)) (implies (and (neq (add (mul (slice fw_line 15 4) 16) 8) fw_line) (eq (mem_read dvalid (add (mul (slice fw_line 15 4) 16) 8)) 1)) (neq (mem_read dtag (add (mul (slice fw_line 15 4) 16) 8)) fw_tag)) (implies (and (neq (add (mul (slice fw_line 15 4) 16) 9) fw_line) (eq (mem_read dvalid (add (mul (slice fw_line 15 4) 16) 9)) 1)) (neq (mem_read dtag (add (mul (slice fw_line 15 4) 16) 9)) fw_tag)) (implies (and (neq (add (mul (slice fw_line 15 4) 16) 10) fw_line) (eq (mem_read dvalid (add (mul (slice fw_line 15 4) 16) 10)) 1)) (neq (mem_read dtag (add (mul (slice fw_line 15 4) 16) 10)) fw_tag)) (implies (and (neq (add (mul (slice fw_line 15 4) 16) 11) fw_line) (eq (mem_read dvalid (add (mul (slice fw_line 15 4) 16) 11)) 1)) (neq (mem_read dtag (add (mul (slice fw_line 15 4) 16) 11)) fw_tag)) (implies (and (neq (add (mul (slice fw_line 15 4) 16) 12) fw_line) (eq (mem_read dvalid (add (mul (slice fw_line 15 4) 16) 12)) 1)) (neq (mem_read dtag (add (mul (slice fw_line 15 4) 16) 12)) fw_tag)) (implies (and (neq (add (mul (slice fw_line 15 4) 16) 13) fw_line) (eq (mem_read dvalid (add (mul (slice fw_line 15 4) 16) 13)) 1)) (neq (mem_read dtag (add (mul (slice fw_line 15 4) 16) 13)) fw_tag)) (implies (and (neq (add (mul (slice fw_line 15 4) 16) 14) fw_line) (eq (mem_read dvalid (add (mul (slice fw_line 15 4) 16) 14)) 1)) (neq (mem_read dtag (add (mul (slice fw_line 15 4) 16) 14)) fw_tag)) (implies (and (neq (add (mul (slice fw_line 15 4) 16) 15) fw_line) (eq (mem_read dvalid (add (mul (slice fw_line 15 4) 16) 15)) 1)) (neq (mem_read dtag (add (mul (slice fw_line 15 4) 16) 15)) fw_tag))) (implies (eq (mem_read dresv fw_line) 1) (and (eq (mem_read hvalid fw_free_slot) 1) (and (eq (mem_read htag fw_free_slot) (mem_read dtag fw_line)) (eq (mem_read hset fw_free_slot) (slice fw_line 15 4))))) (implies (eq fw_dirty 1) (and (implies (eq (mem_read hvalid 0) 1) (and (neq (mem_read htag 0) fw_tag) (neq (mem_read hset 0) (slice fw_line 15 4)))) (implies (eq (mem_read hvalid 1) 1) (and (neq (mem_read htag 1) fw_tag) (neq (mem_read hset 1) (slice fw_line 15 4)))) (implies (eq (mem_read hvalid 2) 1) (and (neq (mem_read htag 2) fw_tag) (neq (mem_read hset 2) (slice fw_line 15 4)))) (implies (eq (mem_read hvalid 3) 1) (and (neq (mem_read htag 3) fw_tag) (neq (mem_read hset 3) (slice fw_line 15 4)))) (implies (eq (mem_read hvalid 4) 1) (and (neq (mem_read htag 4) fw_tag) (neq (mem_read hset 4) (slice fw_line 15 4)))) (implies (eq (mem_read hvalid 5) 1) (and (neq (mem_read htag 5) fw_tag) (neq (mem_read hset 5) (slice fw_line 15 4)))) (implies (eq (mem_read hvalid 6) 1) (and (neq (mem_read htag 6) fw_tag) (neq (mem_read hset 6) (slice fw_line 15 4)))) (implies (eq (mem_read hvalid 7) 1) (and (neq (mem_read htag 7) fw_tag) (neq (mem_read hset 7) (slice fw_line 15 4)))) (implies (eq (mem_read hvalid 8) 1) (and (neq (mem_read htag 8) fw_tag) (neq (mem_read hset 8) (slice fw_line 15 4)))) (implies (eq (mem_read hvalid 9) 1) (and (neq (mem_read htag 9) fw_tag) (neq (mem_read hset 9) (slice fw_line 15 4)))) (implies (eq (mem_read hvalid 10) 1) (and (neq (mem_read htag 10) fw_tag) (neq (mem_read hset 10) (slice fw_line 15 4)))) (implies (eq (mem_read hvalid 11) 1) (and (neq (mem_read htag 11) fw_tag) (neq (mem_read hset 11) (slice fw_line 15 4)))) (implies (eq (mem_read hvalid 12) 1) (and (neq (mem_read htag 12) fw_tag) (neq (mem_read hset 12) (slice fw_line 15 4)))) (implies (eq (mem_read hvalid 13) 1) (and (neq (mem_read htag 13) fw_tag) (neq (mem_read hset 13) (slice fw_line 15 4)))) (implies (eq (mem_read hvalid 14) 1) (and (neq (mem_read htag 14) fw_tag) (neq (mem_read hset 14) (slice fw_line 15 4)))) (implies (eq (mem_read hvalid 15) 1) (and (neq (mem_read htag 15) fw_tag) (neq (mem_read hset 15) (slice fw_line 15 4)))) (implies (eq (mem_read hvalid 16) 1) (and (neq (mem_read htag 16) fw_tag) (neq (mem_read hset 16) (slice fw_line 15 4)))) (implies (eq (mem_read hvalid 17) 1) (and (neq (mem_read htag 17) fw_tag) (neq (mem_read hset 17) (slice fw_line 15 4)))) (implies (eq (mem_read hvalid 18) 1) (and (neq (mem_read htag 18) fw_tag) (neq (mem_read hset 18) (slice fw_line 15 4)))))))
      action:
        - (mem_write dvalid fw_line 1)
        - (mem_write ddirty fw_line fw_dirty)
        - (mem_write dtag fw_line fw_tag)
        - (mem_write dresv fw_line 0)
        - (mem_write hvalid fw_free_slot (ite (eq (mem_read dresv fw_line) 1) 0 (mem_read hvalid fw_free_slot)))
    - name: take
      condition: (and tk_en (or (not fw_en) (neq tk_way fw_line)) (eq (mem_read dvalid tk_way) 1) (eq (mem_read ddirty tk_way) 1) (eq (mem_read dresv tk_way) 0) (eq (mem_read hvalid tk_slot) 0) (lt tk_slot 19) (and (implies (eq (mem_read hvalid 0) 1) (and (neq (mem_read htag 0) (mem_read dtag tk_way)) (neq (mem_read hset 0) (slice tk_way 15 4)))) (implies (eq (mem_read hvalid 1) 1) (and (neq (mem_read htag 1) (mem_read dtag tk_way)) (neq (mem_read hset 1) (slice tk_way 15 4)))) (implies (eq (mem_read hvalid 2) 1) (and (neq (mem_read htag 2) (mem_read dtag tk_way)) (neq (mem_read hset 2) (slice tk_way 15 4)))) (implies (eq (mem_read hvalid 3) 1) (and (neq (mem_read htag 3) (mem_read dtag tk_way)) (neq (mem_read hset 3) (slice tk_way 15 4)))) (implies (eq (mem_read hvalid 4) 1) (and (neq (mem_read htag 4) (mem_read dtag tk_way)) (neq (mem_read hset 4) (slice tk_way 15 4)))) (implies (eq (mem_read hvalid 5) 1) (and (neq (mem_read htag 5) (mem_read dtag tk_way)) (neq (mem_read hset 5) (slice tk_way 15 4)))) (implies (eq (mem_read hvalid 6) 1) (and (neq (mem_read htag 6) (mem_read dtag tk_way)) (neq (mem_read hset 6) (slice tk_way 15 4)))) (implies (eq (mem_read hvalid 7) 1) (and (neq (mem_read htag 7) (mem_read dtag tk_way)) (neq (mem_read hset 7) (slice tk_way 15 4)))) (implies (eq (mem_read hvalid 8) 1) (and (neq (mem_read htag 8) (mem_read dtag tk_way)) (neq (mem_read hset 8) (slice tk_way 15 4)))) (implies (eq (mem_read hvalid 9) 1) (and (neq (mem_read htag 9) (mem_read dtag tk_way)) (neq (mem_read hset 9) (slice tk_way 15 4)))) (implies (eq (mem_read hvalid 10) 1) (and (neq (mem_read htag 10) (mem_read dtag tk_way)) (neq (mem_read hset 10) (slice tk_way 15 4)))) (implies (eq (mem_read hvalid 11) 1) (and (neq (mem_read htag 11) (mem_read dtag tk_way)) (neq (mem_read hset 11) (slice tk_way 15 4)))) (implies (eq (mem_read hvalid 12) 1) (and (neq (mem_read htag 12) (mem_read dtag tk_way)) (neq (mem_read hset 12) (slice tk_way 15 4)))) (implies (eq (mem_read hvalid 13) 1) (and (neq (mem_read htag 13) (mem_read dtag tk_way)) (neq (mem_read hset 13) (slice tk_way 15 4)))) (implies (eq (mem_read hvalid 14) 1) (and (neq (mem_read htag 14) (mem_read dtag tk_way)) (neq (mem_read hset 14) (slice tk_way 15 4)))) (implies (eq (mem_read hvalid 15) 1) (and (neq (mem_read htag 15) (mem_read dtag tk_way)) (neq (mem_read hset 15) (slice tk_way 15 4)))) (implies (eq (mem_read hvalid 16) 1) (and (neq (mem_read htag 16) (mem_read dtag tk_way)) (neq (mem_read hset 16) (slice tk_way 15 4)))) (implies (eq (mem_read hvalid 17) 1) (and (neq (mem_read htag 17) (mem_read dtag tk_way)) (neq (mem_read hset 17) (slice tk_way 15 4)))) (implies (eq (mem_read hvalid 18) 1) (and (neq (mem_read htag 18) (mem_read dtag tk_way)) (neq (mem_read hset 18) (slice tk_way 15 4))))))
      action:
        - (mem_write hvalid tk_slot 1)
        - (mem_write htag tk_slot (mem_read dtag tk_way))
        - (mem_write hset tk_slot (slice tk_way 15 4))
        - (mem_write dresv tk_way 1)
    - name: store_dirty
      condition: (and (not fw_en) st_dirty_en (eq (mem_read dvalid st_dirty_line) 1) (eq (mem_read dresv st_dirty_line) 0))
      action:
        - (mem_write ddirty st_dirty_line 1)
  properties:
    - name: reserved_implies_holder_exists
      kind: safety
      expression:
        kind: always
        operand: (implies (eq (mem_read dresv chk_i) 1) (or (and (eq (mem_read hvalid 0) 1) (and (eq (mem_read htag 0) (mem_read dtag chk_i)) (eq (mem_read hset 0) (slice chk_i 15 4)))) (and (eq (mem_read hvalid 1) 1) (and (eq (mem_read htag 1) (mem_read dtag chk_i)) (eq (mem_read hset 1) (slice chk_i 15 4)))) (and (eq (mem_read hvalid 2) 1) (and (eq (mem_read htag 2) (mem_read dtag chk_i)) (eq (mem_read hset 2) (slice chk_i 15 4)))) (and (eq (mem_read hvalid 3) 1) (and (eq (mem_read htag 3) (mem_read dtag chk_i)) (eq (mem_read hset 3) (slice chk_i 15 4)))) (and (eq (mem_read hvalid 4) 1) (and (eq (mem_read htag 4) (mem_read dtag chk_i)) (eq (mem_read hset 4) (slice chk_i 15 4)))) (and (eq (mem_read hvalid 5) 1) (and (eq (mem_read htag 5) (mem_read dtag chk_i)) (eq (mem_read hset 5) (slice chk_i 15 4)))) (and (eq (mem_read hvalid 6) 1) (and (eq (mem_read htag 6) (mem_read dtag chk_i)) (eq (mem_read hset 6) (slice chk_i 15 4)))) (and (eq (mem_read hvalid 7) 1) (and (eq (mem_read htag 7) (mem_read dtag chk_i)) (eq (mem_read hset 7) (slice chk_i 15 4)))) (and (eq (mem_read hvalid 8) 1) (and (eq (mem_read htag 8) (mem_read dtag chk_i)) (eq (mem_read hset 8) (slice chk_i 15 4)))) (and (eq (mem_read hvalid 9) 1) (and (eq (mem_read htag 9) (mem_read dtag chk_i)) (eq (mem_read hset 9) (slice chk_i 15 4)))) (and (eq (mem_read hvalid 10) 1) (and (eq (mem_read htag 10) (mem_read dtag chk_i)) (eq (mem_read hset 10) (slice chk_i 15 4)))) (and (eq (mem_read hvalid 11) 1) (and (eq (mem_read htag 11) (mem_read dtag chk_i)) (eq (mem_read hset 11) (slice chk_i 15 4)))) (and (eq (mem_read hvalid 12) 1) (and (eq (mem_read htag 12) (mem_read dtag chk_i)) (eq (mem_read hset 12) (slice chk_i 15 4)))) (and (eq (mem_read hvalid 13) 1) (and (eq (mem_read htag 13) (mem_read dtag chk_i)) (eq (mem_read hset 13) (slice chk_i 15 4)))) (and (eq (mem_read hvalid 14) 1) (and (eq (mem_read htag 14) (mem_read dtag chk_i)) (eq (mem_read hset 14) (slice chk_i 15 4)))) (and (eq (mem_read hvalid 15) 1) (and (eq (mem_read htag 15) (mem_read dtag chk_i)) (eq (mem_read hset 15) (slice chk_i 15 4)))) (and (eq (mem_read hvalid 16) 1) (and (eq (mem_read htag 16) (mem_read dtag chk_i)) (eq (mem_read hset 16) (slice chk_i 15 4)))) (and (eq (mem_read hvalid 17) 1) (and (eq (mem_read htag 17) (mem_read dtag chk_i)) (eq (mem_read hset 17) (slice chk_i 15 4)))) (and (eq (mem_read hvalid 18) 1) (and (eq (mem_read htag 18) (mem_read dtag chk_i)) (eq (mem_read hset 18) (slice chk_i 15 4))))))
    - name: dirty_implies_valid
      kind: invariant
      expression:
        kind: always
        operand: (implies (eq (mem_read ddirty chk_i) 1) (eq (mem_read dvalid chk_i) 1))
    - name: resident_unique
      kind: safety
      expression:
        kind: always
        operand: (implies
          (and (and (eq (mem_read dvalid chk_i) 1) (eq (mem_read dvalid chk_j) 1))
            (and (eq (slice chk_i 15 4) (slice chk_j 15 4))
              (eq (mem_read dtag chk_i) (mem_read dtag chk_j))))
          (eq chk_i chk_j))
    - name: holder_line_unique
      kind: safety
      expression:
        kind: always
        operand: (implies
          (and (and (and (lt chk_h 19) (lt (slice chk_j 4 0) 19))
            (and (eq (mem_read hvalid chk_h) 1) (eq (mem_read hvalid (slice chk_j 4 0)) 1)))
            (and (eq (mem_read htag chk_h) (mem_read htag (slice chk_j 4 0)))
              (eq (mem_read hset chk_h) (mem_read hset (slice chk_j 4 0)))))
          (eq chk_h (slice chk_j 4 0)))
    - name: reserved_implies_valid
      kind: invariant
      expression:
        kind: always
        operand: (implies (eq (mem_read dresv chk_i) 1) (eq (mem_read dvalid chk_i) 1))
    - name: held_dirty_line_is_reserved
      kind: safety
      expression:
        kind: always
        operand: (implies
          (and (and (lt chk_h 19) (eq (mem_read hvalid chk_h) 1))
            (and (eq (mem_read dvalid chk_i) 1)
              (and (eq (mem_read ddirty chk_i) 1)
                (and (eq (mem_read htag chk_h) (mem_read dtag chk_i))
                  (eq (mem_read hset chk_h) (slice chk_i 15 4))))))
          (eq (mem_read dresv chk_i) 1))
"""

pytestmark = pytest.mark.skipif(
    not shutil.which("z3"), reason="z3 binary not available")


def _load(tmp_path):
    from isir.lowering.ast_to_isir import convert_ast_to_isir_module
    from isir.parser.parser import parse_isir
    f = tmp_path / "evict_ownership.isir"
    f.write_text(SPEC)
    return convert_ast_to_isir_module(parse_isir(str(f)).module)


def _preds(spec):
    from isir.verification.sat_gate.function_inliner import functions_of, inline_functions
    from isir.verification.sat_gate.isir_bridge import always_operand
    f = functions_of(spec)
    return {
        n: inline_functions(always_operand(spec, n), f)
        for n in ("reserved_implies_holder_exists", "reserved_implies_valid",
                  "resident_unique", "dirty_implies_valid")
    }


def test_reserved_implies_holder_exists(tmp_path):
    from isir.verification.sat_gate.quantified_induction import prove_inductive
    spec = _load(tmp_path)
    p = _preds(spec)
    base, step = prove_inductive(
        spec, p["reserved_implies_holder_exists"],
        [p["reserved_implies_valid"], p["resident_unique"]],
        ["chk_i", "chk_j"], ["chk_i"])
    assert (base, step) == ("unsat", "unsat")


def test_held_dirty_line_is_reserved_via_iweak(tmp_path):
    from isir.verification.sat_gate.quantified_induction import prove_inductive
    spec = _load(tmp_path)
    p = _preds(spec)
    iweak = parse_sexpr(
        "(implies (and (eq (mem_read hvalid chk_h) 1)"
        " (eq (mem_read dvalid chk_i) 1)"
        " (eq (mem_read htag chk_h) (mem_read dtag chk_i))"
        " (eq (mem_read hset chk_h) (slice chk_i 15 4)))"
        " (eq (mem_read dresv chk_i) 1))")
    ways = [
        "(and (eq (mem_read dvalid (add (mul (mem_read hset chk_h) 16) %d)) 1)"
        " (eq (mem_read dtag (add (mul (mem_read hset chk_h) 16) %d))"
        "     (mem_read htag chk_h))"
        " (eq (mem_read dresv (add (mul (mem_read hset chk_h) 16) %d)) 1))" % (k, k, k)
        for k in range(16)
    ]
    v1 = parse_sexpr("(implies (eq (mem_read hvalid chk_h) 1) (or " + " ".join(ways) + "))")
    hlu = parse_sexpr(
        "(implies (and (eq (mem_read hvalid chk_h) 1)"
        " (eq (mem_read hvalid chk_h2) 1)"
        " (eq (mem_read htag chk_h) (mem_read htag chk_h2))"
        " (eq (mem_read hset chk_h) (mem_read hset chk_h2)))"
        " (eq chk_h chk_h2))")
    base, step = prove_inductive(
        spec, iweak, [v1, p["resident_unique"], p["reserved_implies_valid"],
                      p["dirty_implies_valid"], hlu],
        ["chk_h", "chk_i", "chk_j", "chk_h2"], ["chk_h", "chk_i"],
        {"chk_h2": 5})
    assert (base, step) == ("unsat", "unsat")


def test_reserved_implies_holder_exists_auto_strengthening(tmp_path):
    """prove_spec_property: auto check-input detection + default strengthening."""
    from isir.verification.sat_gate.quantified_induction import prove_spec_property
    spec = _load(tmp_path)
    base, step = prove_spec_property(spec, "reserved_implies_holder_exists")
    assert (base, step) == ("unsat", "unsat")


def test_held_dirty_line_is_reserved_auto(tmp_path):
    """prove_spec_property closes held_dirty via auto-generated ownership lemmas."""
    from isir.verification.sat_gate.quantified_induction import prove_spec_property
    spec = _load(tmp_path)
    base, step = prove_spec_property(spec, "held_dirty_line_is_reserved")
    assert (base, step) == ("unsat", "unsat")
