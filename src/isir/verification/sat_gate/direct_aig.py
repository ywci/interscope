# src/isir/verification/sat_gate/direct_aig.py
#
# Direct ISIR->AIG: record the gate DAG (AND + complemented edges) while the
# BitBlaster bit-blasts, instead of Tseitin-encoding to CNF and round-tripping.
# emit() renumbers the CNF variables to AIGER: interned signals become inputs,
# gate outputs become AND gates, constants become 0/1, and the direct clauses
# (init / not-inv / primed-eq) become ORs ANDed into the bad output.

from __future__ import annotations

from typing import Dict, List, Tuple


class AigRecorder:
    def __init__(self) -> None:
        self.and_nodes: List[Tuple[int, int, int]] = []  # (out_var, r0, r1)
        self.lit_of: Dict[int, int] = {}                 # var -> "var is true" lit
        self.constraints: List[List[int]] = []           # DIMACS clauses (direct)
        self._extra = 0

    def _fresh(self) -> int:
        # XOR needs two auxiliary variables beyond the caller's `out`; number
        # them far above any CNF var so they never collide.
        self._extra += 1
        return 1_000_000 + self._extra

    def _lit(self, v: int) -> int:
        return self.lit_of.get(v, 2 * v)

    def and_(self, out: int, a: int, b: int) -> None:
        self.and_nodes.append((out, self._lit(a), self._lit(b)))
        self.lit_of[out] = 2 * out

    def or_(self, out: int, a: int, b: int) -> None:
        # out = a OR b = NOT( NOT a AND NOT b ): node with complemented inputs
        # and a complemented output.
        self.and_nodes.append((out, self._lit(a) ^ 1, self._lit(b) ^ 1))
        self.lit_of[out] = 2 * out + 1

    def not_(self, out: int, a: int) -> None:
        self.lit_of[out] = self._lit(a) ^ 1

    def xor_(self, out: int, a: int, b: int) -> None:
        # out = a XOR b = (NOT a AND b) OR (a AND NOT b)
        t1, t2 = self._fresh(), self._fresh()
        self.and_nodes.append((t1, self._lit(a) ^ 1, self._lit(b)))   # t1 = ¬a ∧ b
        self.lit_of[t1] = 2 * t1
        self.and_nodes.append((t2, self._lit(a), self._lit(b) ^ 1))   # t2 = a ∧ ¬b
        self.lit_of[t2] = 2 * t2
        self.and_nodes.append((out, 2 * t1 + 1, 2 * t2 + 1))          # out = ¬(¬t1 ∧ ¬t2)
        self.lit_of[out] = 2 * out + 1

    def const(self, v: int, val: int) -> None:
        self.lit_of[v] = val

    def clause(self, lits: List[int]) -> None:
        self.constraints.append(list(lits))

    def emit(self, symbol_table) -> bytes:
        """Renumber to AIGER and AND the constraint ORs into the bad output."""
        from isir.verification.sat_gate import aiger

        signal_vars = sorted(symbol_table._var_to_sym.keys())
        final: Dict[int, int] = {}
        for i, v in enumerate(signal_vars):
            final[v] = i + 1
        I = len(signal_vars)
        idx = I
        for (out, _r0, _r1) in self.and_nodes:
            if out not in final:
                idx += 1
                final[out] = idx

        def renum(lit: int) -> int:
            if lit in (0, 1):
                return lit
            v, neg = lit >> 1, lit & 1
            return (final[v] << 1) | neg

        net: dict = dict(M=I, I=I, L=0, O=0, A=0, B=1, C=0, J=0, F=0,
                         latch_next=[], outputs=[], bad=[0], constraints=[],
                         justice=[], fairness=[], ands=[], symbols={})
        for (out, r0, r1) in self.and_nodes:
            x, y = renum(r0), renum(r1)
            if x < y:                      # AIGER delta2 = r0 - r1 must be >= 0
                x, y = y, x
            net["ands"].append((final[out] << 1, x, y))

        conj = None
        for cl in self.constraints:
            if not cl:
                return _const_aig(I, 0)   # empty clause -> formula is false
            lits = [self.lit_of.get(abs(l), 2 * abs(l)) ^ (0 if l > 0 else 1)
                    for l in cl]
            lits = [renum(l) for l in lits]
            or_lit = aiger._lit_or(net, lits)
            conj = or_lit if conj is None else aiger._add_and(net, conj, or_lit)

        net["bad"] = [conj if conj is not None else 0]
        net["A"] = len(net["ands"])
        net["M"] = net["I"] + net["L"] + net["A"]
        return aiger.write(net)

    def copy(self) -> "AigRecorder":
        new = AigRecorder()
        new.and_nodes = list(self.and_nodes)
        new.lit_of = dict(self.lit_of)
        new.constraints = [list(c) for c in self.constraints]
        new._extra = self._extra
        return new


def _const_aig(I: int, val: int) -> bytes:
    from isir.verification.sat_gate import aiger
    net = dict(M=I, I=I, L=0, O=0, A=0, B=1, C=0, J=0, F=0,
               latch_next=[], outputs=[], bad=[val], constraints=[],
               justice=[], fairness=[], ands=[], symbols={})
    return aiger.write(net)
